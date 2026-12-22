# CRO Audit — 松果CAM KitchenAgent · SOTA 交互 **Inside-Out**（2026-12-22 第九轮）

- 日期：2026-12-22
- 范围：做菜中「计时加时 / 闹钟响后再等一会儿」口令 → 内核时序（运行/暂停/已响/未挂锚/无计时临时计时）→ VoiceFlow 与板端 UI 外显
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 与前几轮关系：
  - 第一至五轮：社交触点 → 关系内核 → 对话账本/可解释推荐/停播 → 选项澄清/回退 → 跨轮忌口偏好；
  - 第六、七轮：跨重启续做 → 时间感知与「先确认」提示；
  - 第八轮 `...ROUND8.md`：做菜中暂停/恢复本步计时（冻结剩余 / tick 不误响 / 长暂停提醒）；
  - 本轮：补齐暂停/续做之后的**厨房时序控制**——计时还在走时要能顺延；闹钟已响/已过点时要能「再等2分钟」snooze；暂停中也能加时；本步没设计时的步骤要能临时计时；并守住「不猜默认、不过度加时、不持久化临时状态、重新进入按原始时长计满」边界。
- 基准：无真实用户漏斗/留存数据；`L_CRO` 不编造。

## 结论

- 当前阶段：冷启动（竞赛演示 + 家庭试用期），主路径可跑通，真实用户基线未知。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实埋点，未知项不当作 0 损失；本轮修的是厨房时序中的**用户控制 / 防误响 / 状态诚实 / 防语义漂移**体验漏损。
- GATE：**PASS**（无 P0；加时只依赖本地确定性状态机；模糊时长只澄清不猜；>30 分钟诚实拒绝；否定句「不要加时/不要再等2分钟」不反着执行；裸「暂停/继续/我回来了」保持旧语义；临时计时/snooze 不写快照；不宣称控制灶火硬件）。
- 最大加权损失分项（定性）：**Experience / Activation / Retention**——计时到点/快到时用户最常说的一句话是「再等两分钟」；
  1. 第八轮之前做菜中接电话可以暂停计时，但计时运行中或响后没有「加时」入口：用户只能干等、重来或忽略提醒；
  2. 若简单把「再等/加时」配一个默认时长（如 1 分钟），会替用户猜时间；若允许无限加时或不设上限，会削弱闹钟可信度；
  3. 若加时/snooze 持久化或切步/重做继承，重启或重做时会带着旧覆盖时长，违背第六至八轮「不猜、重新计满」边界；
  4. SOTA 语音 Agent 的厨房时序应做到：**运行中顺延截止时刻、暂停中只改剩余并保持暂停、响后从此刻重新计 N 秒、模糊时澄清、超长诚实拒绝、本轮加时不污染其他步骤与重启**。
- 本轮先做什么（已落地）：
  1. `kitchen/interaction.py`（口令单一真源）：新增 `parse_timer_extend_request` / `is_timer_extend_request`（`:413/:449`）与 `_parse_extend_duration` / `_parse_extend_duration_clause`（`:344/:396`），上限 `_TIMER_EXTEND_MAX_SEC=1800`（`:305`）：
     - 明确时长：再等2分钟 / 等2分钟 / 再加1分钟 / 加2分钟 / 延长2分钟 / 多2分钟 / 多等2分钟 / 再煮2分钟 / 把计时加2分钟 / 加时2分钟 / 再等两分钟 / 两分半 / 一分半钟 / 1分30秒 / 30秒 / 半分钟；
     - 自然从句：「再等2分钟我去接个电话」截取开头时长；中文数字与阿拉伯数字混排可用；
     - 模糊时长（再等一会儿 / 等一下 / 再煮一会 / 加时 / 延时 / 延长一点 / 再延长一点 / 再加点时间 / 延长计时 等）返回 `{"kind":"vague"}`，由内核澄清不猜默认值；
     - 超长（如再等31分钟）保留真实秒数并标 `too_long=True`，交内核诚实拒绝；否定「不要加时/不要再等2分钟/别延长计时」返回 None 并由 `cooking._is_negated`（`:1667`）判为 `negated`。
  2. `kitchen/cooking.py`（内核状态机）：
     - 新增 `_extra_sec`（运行中累计追加秒数）与 `_timer_override`（snooze 覆盖本次计时秒数）（`:713-714`）及 `_timer_sec`（`:786`）统一有效时长；`start` 清空（`:811`）；
     - `extend_timer(sec=None, now=None)`（`:1250`）覆盖五种时序：
       - **运行中**：`_extra_sec[idx] += add`，新剩余 = 旧剩余 + add，截止时刻顺延而非重计满（`extended_running`）；
       - **暂停中**：`_extra_sec[idx] += add` 且冻结剩余 `_paused[idx] += add`，保持暂停不擅自恢复；若暂停已 ≥600s 追加「已经暂停较久，继续前先确认食材和火候」（`extended_paused`，`stale_pause`）；
       - **已响**：清 `_fired`、设 `_timer_override[idx]=add`、按 now 重挂锚点，从此刻再等 N 秒（`snoozed_fired`）；
       - **已过点未播报**：同样从此刻重新计 N 秒（`snoozed_due`），不补响旧闹钟；
       - **未挂锚（重启恢复后的 idle）**：按 now 挂锚 + override 计 N 秒（`armed_idle`）；
       - **本步无计时**：向 `self.timers` 追加一个 `at=idx` 的临时计时（不改原始菜谱/共享模板），按 now 挂锚，到点播报「临时加时…」（`ad_hoc`）；
       - 诚实拒绝：`need_duration`（要再等多久？一次最多30分钟）/ `invalid`（非正/脏值）/ `too_long`（一次最多加30分钟，可分开说）/ `done` / `not_started`；
       - 返回统一带 `timer_cmd:"extend"`、`timer_extended`、`timer_paused`、`ok`、`reason`、`remaining`、`added_sec`、`ad_hoc`（适用时）。
     - 有效时长接入：`timer_view`（`:1397`）、`tick`（`:1459`）按 `_timer_sec` 判断到点与播报时长；`status`/`pause_timer`/`resume_timer` 已改用有效时长；
     - 时序清理：`next` 目标步若存在旧加时/覆盖先清掉并重挂（`:925-929`）；`rearm_current` 清当前步覆盖/加时（`:958-959`）；`switch` 切步/重做清目标步（`:1015-1016`）；`undo` 清目标之后步（`:877-878`）；`start` 全清；
     - `to_dict` 不写 `_extra_sec` / `_timer_override` / 临时计时；重启恢复后按原始菜谱时长 `rearm_current` 重新计满；
     - `parse_command`（`:1702`）在暂停/恢复之后接入加时（`:1724-1728`）：明确时长 -> `("extend_timer", sec)`，模糊 -> `("extend_timer", None)`；`_is_negated` 纳入 `is_timer_extend_request(rest)`；`handle`（`:1502`）派发（`:1570`），否定文本含计时/加时/再等时回「好，计时先不动——需要时叫『下一步』」；沿用 1.2s 防抖。
  3. `kitchen/voice_flow.py`：`classify_intent` 把 `extend_timer` 纳入 `cook_cmd`（`:396`）；未开做时计时前置块纳入加时（`:1063-1086`），明确说「现在没有正在做的菜，也没有可加时的计时。」（`reason="not_cooking"`, `timer_cmd="extend"`）；做菜中 `cook.handle` 结果原样透传。
  4. `kitchen/board_ui.py`：
     - 未开做计时口令块纳入加时（`:3549-3578`），事件 `cook_timer_extend`（`ok=False, reason="not_cooking"`）；
     - 做菜中 `voice_cook_cmd` 增加 `timer_extended`（`:3612`）；`timer_cmd=="extend"` 映射 `cook_timer_extend` 事件（`:3618`）与 `cook/timer_extend` 审计（`:3648`，title「计时加时」），meta 含 `remaining`/`paused_for`/`added_sec`/`ad_hoc`/`reason`；`_sync_cook_ui` 复用 `timer_cmd` 展示 screen/voice；`_timer_label`（`:893`）沿用 running/paused/fired/idle 标签，加时后按有效剩余显示。
- 预期主指标变化：**加时意图成功执行率**（说「再等/再加」后 `cook_timer_extend ok=True` 的比例）、**加时后到点准确率**（运行中顺延/响后 snooze 是否按新时长只响一次）、**模糊加时澄清完成率**（追问后用户补时长并成功）、**旧语义误伤率**（裸暂停/继续/我回来了目标 0）。
- 基线状态：**未知**（仍需真实 7–14 天埋点建立基线；本轮提供 `cook_timer_extend` 与 `added_sec` / `reason` / `ad_hoc` 维度，不伪造线上值）。

## SOTA 交互对照（本轮范围）

| 能力 | 常见 SOTA 语音 Agent 基线 | 本轮之前 | 本轮实现 | 证据等级 | 诚实边界 |
|---|---|---|---|---|---|
| 运行中加时 | 用户可以顺延正在进行的计时/任务截止点 | 只能暂停/恢复或下一步；不能顺延 | `extend_timer` 运行中 `_extra_sec += add`，新剩余 = 旧剩余 + add；300s 走到 100s 加 60s → 剩 260s、t=360 才响 | E2 | 只影响设备软件计时，不控制灶火/烤箱硬件 |
| 响后 snooze | 闹钟响后说「再等 N 分钟」应从此刻重新计 N 秒、只再响一次 | 响后只能下一步/重复/状态 | fired/due 清 `_fired`、设 `_timer_override=add` 重挂锚点；snooze 后 tick 播报使用有效秒数 N；旧闹钟不补响 | E2 | 只 snooze 当前步；同一时刻只对当前步一个主计时语义负责 |
| 暂停中加时 | 暂停态修改剩余不应偷偷恢复计时 | 暂停中无加时入口 | `_paused[idx] += add` 且保持 paused；tick 仍不响；继续后按加长后的剩余走（到点=恢复时刻+新剩余） | E2 | 长暂停仍沿用第八轮 ≥10 分钟提醒，不阻断、不重置 |
| 无计时步骤临时计时 | 用户可临时说「再煮2分钟」启动计时 | 无计时步骤说计时口令无入口 | 向 `self.timers` 追加当前步临时计时，不改原始菜谱；到点播报「临时加时…」 | E2 | 临时计时仅会话内有效，不持久化；重启后当前步仍无计时 |
| 防猜测 / 上限 | 模糊意图要澄清，不能替用户编默认时长；设合理上限 | 无加时概念 | vague -> `need_duration`「要再等多久？…一次最多30分钟」；>1800s -> `too_long`「一次最多加30分钟；想再久可以分两次说」；非正值 `invalid` | E2 | 30 分钟是产品上限，不是食品安全阈值 |
| 语义边界与否定 | 具体口令不抢旧语义，否定不能反着执行 | 裸暂停/继续/我回来了有既有语义 | 加时只收显式「再等/再加/延长/加时/再煮…」；「不要加时/不要再等2分钟/别延长计时」= negated 且回「计时先不动」；裸暂停/继续/我回来了不变 | E2 | 「等一下」现在按模糊加时澄清（不再落 unknown）；极端口语混合句仍需分开说 |
| 状态可见与可衡量 | 事件可区分运行中/暂停中/响后 snooze/临时计时 | 无加时事件/审计 | `cook_timer_extend` 事件 + `cook/timer_extend` 审计，带 `added_sec`/`remaining`/`reason`/`ad_hoc`；`voice_cook_cmd` 带 `timer_extended`；未开做 `ok=False, reason=not_cooking` | E2 | 只记结构化事件与文本摘要，不存原始音频 |
| 重启/切步边界 | 不把本轮临时加时强加给重做/重启后的用户 | 第八轮续做重新计满 | `to_dict` 不写 extra/override/临时计时；next/switch/undo/rearm/start 清旧加时覆盖；重启恢复 idle，续做/重做按原始时长计满 | E2 | 旧版 `resume.json` 不含加时字段天然兼容；不做跨设备同步 |

## Inside-Out 分层（本轮架构）

| 层 | 位置 | 负责什么 | 外显出口 |
|---|---|---|---|
| L0 口令语义 | `kitchen/interaction.py:305-450` | 时长解析（中文/阿拉伯/两分半/1分30秒/半分钟/自然从句）；模糊集合；30 分钟上限标记；否定/裸词边界 | 纯 Python，无硬件/网络依赖 |
| L0 计时内核 | `kitchen/cooking.py:713-714,786-792,811,877-878,925-929,958-959,1015-1016,1250-1395,1397,1459,1502,1570,1667,1702,1724-1728` | 有效时长 `_timer_sec`；运行/暂停/已响/未挂锚/无计时五分支；snooze override；临时计时；next/switch/undo/rearm/start 清理；不持久化 | `CookSession` 返回 dict + voice/screen sinks |
| L1 语音编排 | `kitchen/voice_flow.py:396,1063-1086` | classify_intent 纳入 cook_cmd；未开做诚实说明；做菜中透传 `cook.handle` | VoiceFlow 返回 dict + 语音 |
| L2 板端外显/调度 | `kitchen/board_ui.py:893,2744,3549-3578,3612-3665` | 事件/审计/状态栏/计时 chip 复用；未开做诚实事件；主循环 tick 继续只依赖 CookSession | 烹饪页计时 chip、状态栏、TTS、`ui_events.jsonl`、`audit.jsonl` |
| L3 外部触点 | 不新增页面/不替换硬件链路 | 沿用既有 TTS/屏幕/巡检边界；不改安全状态机与硬件契约 | — |

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题（本轮对应） |
|---|---|---:|---|---|
| 到达 / 做菜中 | 用户能否在计时运行中顺延 | 未知；内核覆盖 300s 跑到 100s 加 60s 后 359.9s 不响、360s 响一次（E2） | `cooking.py:1250`；`test_running_extend_extends_deadline_and_fires_once` | 旧版无加时入口，用户只能干等 |
| Activation / 响后 snooze | 闹钟响后说「再等2分钟」能否再响一次 | 未知；内核覆盖 fired/due/idle 三态 snooze（E2） | `cooking.py:1360-1392`；`test_fired_timer_snooze_waits_again_and_voice_uses_extended_duration`；`test_due_timer_not_yet_ticked_snooze_restarts_from_now` | 旧版响后无 snooze，用户可能直接忽略或重来 |
| 系统时序 / 暂停中加时 | 暂停中加时是否保持暂停且恢复后按加长剩余走 | 未知；覆盖暂停 50s 加 30s → 冻结 280s，700s 恢复后 979.9s 不响、980s 响（E2） | `cooking.py:1317-1345`；`test_paused_extend_keeps_paused_and_resume_uses_extended_remaining` | 若加时偷偷恢复计时会误响；若恢复按原始总时长会早响 |
| 厨房时序 / 无计时步骤 | 本步原本没计时能否临时计 N 秒且不改菜谱 | 未知；覆盖无计时凉菜临时计时 120s，到点播报「临时加时…」，原模板 timers 仍为空（E2） | `cooking.py:1292-1316`；`test_ad_hoc_timer_on_step_without_timer` | 旧版无计时步骤没有入口；若写回烹饪会污染共享数据 |
| 状态诚实 / 异常 | 模糊/超长/非法/未开始/完成是否不瞎改状态 | 未知；内核与 VoiceFlow 覆盖 need_duration / too_long / invalid / not_started / done（E2） | `cooking.py:1265-1290`；`test_vague_extend_only_clarifies_without_touching_timer`；`test_too_long_and_invalid_extend_are_rejected_honestly`；`test_not_started_and_done_extend_are_rejected` | 默认猜时长/静默截断会破坏闹钟可信度 |
| 安全边界 / 旧语义 | 裸暂停/继续/我回来了是否不漂移；否定是否不反着执行 | 未知；参数化与 VoiceFlow 测试覆盖 stop/next/safety/negated（E2） | `interaction.py:413-450`；`cooking.py:1667`；`test_extend_negation_and_old_semantics_untouched` | 宽匹配「等」会劫持停播/下一步/安全唤醒；否定反执行会误加时 |
| 跨重启 / 切步 | 本轮加时是否不持久化、重做是否按原始时长 | 未知；快照/next/switch/undo/rearm 测试覆盖（E2） | `cooking.py:925-929,958-959,1015-1016`；`test_extend_state_not_persisted_in_snapshot`；`test_switch_and_undo_reenter_with_original_duration` | 继承旧加时会让重做/续做多等；持久化会猜状态 |
| Conversion / Referral / Reactivation | 变现 / 分享 / 外部召回 | N/A（本阶段无付费/不做强制分享/外部召回归 VIO） | CRO 边界 | 不强行加社交分享，不打扰 |

## Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A 并重归一化权重；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 加时口令成功率 100%（运行/暂停/响后/无计时均可加时，模糊能澄清） | 未知（实现覆盖五时序，53 例新测全绿） | 未知 | 0.375 | N/A | E2 |
| Retention | 跨重启不猜旧加时；切步/重做/续做按原始时长计满；临时计时不污染菜谱 | 未知（内核 + UI 覆盖） | 未知 | 0.375 | N/A | E2 |
| Experience | 有效时长在 tick/状态/进度/UI 一致；否定与旧语义不漂移；超长诚实拒绝 | 未知（测试覆盖 53 例全绿） | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：不新增页面/弹窗/按钮；烹饪页计时 chip 原位置继续显示「计时 m:ss / 已暂停 m:ss / 计时到点」，状态栏与 TTS 同步说明加时/暂停/继续口令，主 CTA「下一步/结束」不增设。
- **核心入口首屏可见**：烹饪页布局、食材池、按钮不变；语音口令是唯一新增入口（与既有下一步/重复/暂停计时同级），不增加触控负担。
- **命名 / 分类 / 层级**：口令统一收口 `interaction.parse_timer_extend_request`，避免在 VoiceFlow/UI 各写一套正则；计时有效时长统一 `_timer_sec`，UI 标签与状态/进度/tick 播报共用同一有效剩余。
- **排序/推荐/回访入口**：加时/snooze 不改推荐、不改食材池、不改 `resume.json`；续做仍不自动开做；加时后仍由 CookSession 唯一时钟驱动 tick。
- **约束与边界**：
  - 不加时猜测默认值：模糊时长只追问「要再等多久？」；
  - 不无限加时：一次 >30 分钟诚实拒绝，不偷偷截断成 30 分钟；
  - 不写回烹饪：无计时步骤的临时计时仅会话内有效，`NO_TIMER_DISH["timers"]` 与 `cook.dish.get("timers")` 不变；
  - 不持久化本轮加时：`to_dict` 不写 `_extra_sec` / `_timer_override`；重启恢复 idle，续做后按原始时长计满；
  - 不继承旧加时：下一步、切回、撤销、rearm、start 清目标/后续步加时覆盖；
  - 不抢旧语义：裸暂停/继续/我回来了保持 stop/next/safety；否定句回「计时先不动」；
  - 不改安全状态机/唤醒词/告警分级/硬件契约；不宣称真实灶火被加时或自动关火。
- **可衡量**：`ui_events.jsonl` 新增 `cook_timer_extend`（`ok`、`reason`、`remaining`、`paused_for`、`added_sec`、`source`、`text`），`voice_cook_cmd` 增加 `timer_extended`；`audit.jsonl` 新增 `cook/timer_extend`（`added_sec`、`remaining`、`reason`、`ad_hoc`、`dish`、`idx`、`total`、`via`、`source`、`text`）。

## Top 问题（按优先级，本轮已落地）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 计时运行中/闹钟响后没有「再等一会儿/加时」入口，用户只能干等、忽略或重来 | 旧版 `CookSession` 无 extend；`test_running_extend_extends_deadline_and_fires_once`、`test_fired_timer_snooze_waits_again_and_voice_uses_extended_duration`、`test_due_timer_not_yet_ticked_snooze_restarts_from_now` | E2 | 厨房里时间经常需要顺延；响后 snooze 是用户熟悉的闹钟心智 | 运行中顺延截止时刻；响后/过点从此刻重新计 N 秒并清 `_fired`；未挂锚按 N 秒启动；tick 使用有效秒数播报 | 加时意图成功执行率；加时后到点准确率 | 模糊不猜；>30 分钟拒绝；旧闹钟不补响 | `test_running_extend_extends_deadline_and_fires_once`、`test_fired_timer_snooze_waits_again_and_voice_uses_extended_duration`、`test_idle_timer_after_restore_arms_with_extend_duration` |
| P1 | 暂停中加时若偷偷恢复或恢复后按旧剩余会在错误时刻响；无计时步骤缺少临时计时入口 | `cooking.py:1317-1345,1292-1316`；`test_paused_extend_keeps_paused_and_resume_uses_extended_remaining`、`test_ad_hoc_timer_on_step_without_timer` | E2 | 暂停中用户只想把剩余时间加长，恢复时机由自己说「继续计时」决定 | 暂停中 `_paused += add` 且保持 paused；stale 暂停追加火候提醒；恢复按加长剩余走；无计时步追加会话级临时计时不改菜谱；到点播报「临时加时」 | 暂停中加时后恢复成功率；临时计时到点率 | 暂停期间 tick 仍不响；临时计时不持久化、不污染共享菜谱 | `test_paused_extend_keeps_paused_and_resume_uses_extended_remaining`、`test_paused_extend_with_long_pause_adds_stale_reminder`、`test_ad_hoc_timer_on_step_without_timer` |
| P1 | 模糊时长不能替用户猜默认值；超长不能偷偷截断；否定句不能反着执行、宽匹配不能抢旧语义 | `interaction.py:413-450`；`test_vague_extend_only_clarifies_without_touching_timer`、`test_too_long_and_invalid_extend_are_rejected_honestly`、`test_extend_negation_and_old_semantics_untouched` | E2 | 语音 Agent 的可信度来自可预期：用户没说多久就追问、说太久就拒绝、说「不要加时」就不加 | vague 仅澄清；>1800s 回「一次最多加30分钟；想再久可以分两次说」；否定 `negated` 且回「计时先不动」；裸暂停/继续/我回来了保持旧语义 | 模糊澄清完成率；旧语义误伤率 = 0 | 不改变 stop/next/safety 现有测试；不误伤名称含「计时」的名词 | `test_vague_extend_only_clarifies_without_touching_timer`、`test_too_long_and_invalid_extend_are_rejected_honestly`、`test_extend_negation_and_old_semantics_untouched` |
| P2 | 加时/临时计时若持久化或被下一步/切步/重做继承，会让用户多等或污染共享菜谱 | `cooking.py:925-929,958-959,1015-1016,811`；`test_next_does_not_carry_extend_to_following_step`、`test_switch_and_undo_reenter_with_original_duration`、`test_rearm_clears_snooze_override_and_extra`、`test_extend_state_not_persisted_in_snapshot` | E2 | 重做/重启应按菜谱原始时长计满；本轮临时调整不应成为新默认 | `to_dict` 不写 extra/override；next/switch/undo/rearm/start 清旧加时；临时计时不写回烹饪；快照恢复 idle，续做按原始时长 | 重做/重启后时长错误率 = 0 | 旧 `resume.json` 兼容；未开做/完成不崩溃 | `test_next_does_not_carry_extend_to_following_step`、`test_switch_and_undo_reenter_with_original_duration`、`test_rearm_clears_snooze_override_and_extra`、`test_extend_state_not_persisted_in_snapshot` |
| P2 | 加时缺少屏上事件与可复核数据，无法验证用户是否发现入口、是否成功加时 | `board_ui.py:3549-3578,3612-3665`；`test_ui_extend_running_paused_events_and_audit`、`test_ui_extend_ad_hoc_no_timer_step_event_and_audit` | E2 | 只靠语音会漏掉嘈杂厨房；事件与审计是算条件成功率的基础 | `cook_timer_extend` 事件 + `cook/timer_extend` 审计带 `added_sec`/`remaining`/`reason`/`ad_hoc`；未开做 `ok=False, reason=not_cooking`；状态栏/计时 chip 复用既有屏显 | 加时事件后到点完成率 | 事件不记原始音频；审计失败不拖垮 UI；同短语 1.2s 内防抖不重复加时 | `test_ui_extend_running_paused_events_and_audit`、`test_ui_extend_ad_hoc_no_timer_step_event_and_audit`、`test_ui_extend_not_cooking_is_honest` |

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：本轮新增事件：
  - `cook_timer_extend`：`text`、`source`、`ok`、`reason`（extended_running / extended_paused / snoozed_fired / snoozed_due / armed_idle / ad_hoc / need_duration / invalid / too_long / done / not_started / not_cooking）、`remaining`（成功时，秒）、`paused_for`（多数为 null）、`added_sec`（成功时，秒）、`stale`（bool）；
  - `voice_cook_cmd` 扩展 `timer_extended` 布尔；
  - `cook/timer_extend` 审计 meta：`dish`、`idx`、`total`、`via`、`source`、`text`、`reason`、`remaining`、`added_sec`、`ad_hoc`（适用时）；仅 `ok=True` 写审计，失败只进事件（与第八轮口径一致）。
  - 去重沿用 `CookSession.DEBOUNCE_SEC=1.2`：同动作同参数（如连续两次「再加1分钟」）在 1.2s 内返回 `deduped=True` 不重复加时；1.2s 后再说会累加（`test_extend_handle_debounces_same_phrase_like_asr_repeat`）；不同参数（「再等1分钟」→「再多30秒」）不被去重；`cook_timer_extend` 只在 `res["timer_cmd"]` 时记，deduped 无 `timer_cmd` 不重复记。
- **条件成功率 vs 无条件成功率**：
  - 条件指标示例：`cook_timer_extend ok=True / （用户说了可解析的加时口令且在做菜中）`；按 `reason`（运行/暂停/响后/无计时/未开做）、是否模糊、是否超长分组；
  - 无条件指标：每会话加时事件率、模糊澄清后补时长成功率、加时后到点完成率、加时后改口下一步/结束的放弃率；
  - 不能拿单测 53 例或演示样本冒充线上效果，也不能只报条件成功率不看分母。
- **SRM / Power / MDE**：无随机分流、无样本量计算；单台板端 + 竞赛演示/家庭小样本，采用顺序上线 before/after；不宣称统计显著。
- **新奇效应 / 分群异质性**：竞赛评委可能故意说「再等一会儿」试探是否瞎猜、「再等31分钟」试探上限、「不要加时」试探否定、「再等2分钟」试探是否真响；应按演示/家庭、运行中/暂停中/响后/无计时步、是否长暂停分组观察；加时便利性可能提高完成率但也可能让用户过度依赖提示，应同时看加时次数分布与长时加时比例护栏。
- **边界诚实**：
  - 加时/snooze 只调整设备软件计时，不连接灶火/电磁炉/烤箱硬件，不声称自动关火或保证食品安全；
  - 30 分钟是一次加时上限（1800s），不是食品安全阈值；超过则诚实拒绝，让用户分两次说；
  - 模糊时长只澄清，不默认 1 分钟/2 分钟；「等一下」现归入模糊加时澄清（会追问时长），这是有意的语义扩展；
  - 无计时步骤的临时计时只追加到当前 `CookSession.timers`，不写回烹饪模板、不写入快照；会话结束/重启即消失；
  - 加时/snooze 覆盖只在本轮会话有效，next/switch/undo/rearm/start 及重启后按原始菜谱时长重新计满；
  - 多计时器配置在同一步共用同一 `at` 的既有 `_fired:set[int]` 模型未改（当前菜谱数据每步至多一个主计时）；
  - 未改变真实声学/AEC/语音硬件契约，不宣称麦克风识别率或板端真实响应延迟提升。

## 实验计划

- **A / B**：A = 本轮前（无加时/snooze/临时计时，计时到点只能下一步或忽略）；B = 本轮后（运行中顺延 + 暂停中加时 + 响后 snooze + 无计时步临时计时 + 模糊澄清/超长拒绝 + 事件审计）。本轮为低风险打包上线，不宣称单触点因果；下一轮一次只动一个变量（例如模糊澄清话术给示例 vs 不给示例对补时长成功率的影响，顺序对比）。
- **分流**：顺序时间分段 before/after；记录版本、加时原因 `reason`、是否模糊、是否超长、是否暂停中、是否无计时步、是否演示、加时次数。
- **观察周期与样本**：14 天或 ≥20 次做菜会话（≥10 次加时、≥5 次运行中加时、≥5 次响后 snooze、≥3 次暂停中加时、≥3 次无计时步临时计时、≥3 次模糊澄清、≥3 次旧语义/否定边界）。先建基线再估 MDE。
- **成功阈值 / 护栏**：
  - 方向性成功 = 加时意图成功执行率提升；加时后按新时长只响一次（误差 ≤1s）；模糊澄清后补时长成功率提升；响后 snooze 后再吵/再响比例下降；
  - 护栏 = 裸「暂停/继续/我回来了」语义不漂移；否定句不反加时；>30 分钟不偷偷截断；暂停中加时不偷偷恢复、tick 不提前响；临时计时不污染菜谱/快照；切步/重做/重启不继承旧加时；UI 事件/审计不刷屏；巡检 only-output 不被计时提示打扰。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `cook_timer_extend`（新增） | 做菜中识别到加时/再等口令（或未开做时说该口令） | `text`, `source`, `ok`, `reason`, `remaining`, `paused_for`, `added_sec`, `stale` | 加时需求规模、五类时序分布与失败原因（need_duration/too_long/not_started/done/not_cooking）；加时后到点率的分母 |
| `voice_cook_cmd`（扩展） | 做菜中任意语音口令 | 原字段 + `timer_paused`, `timer_resumed`, `timer_extended` | 加时口令与下一步/重复/暂停/回退的相对频次与误触发核查 |
| `cook_timer`（沿用） | 主循环 `tick()` 真正触发到点播报 | `fired`（at 列表）；out 项 `sec` 使用有效秒数 | 护栏：snooze 后只在 now+N 响一次且播报有效时长；暂停中不新增到点 |
| `cook/timer_extend` 审计（新增） | 加时/snooze/临时计时成功（`ok=True`） | `dish`, `idx`, `total`, `via`, `source`, `text`, `reason`, `remaining`, `added_sec`, `ad_hoc` | 审计链复核用户加时成功与原因；失败只在事件中排查 |
| `resume_status_query` / `resume_continue`（沿用） | 做菜中「上次做到哪」/跨重启续做 | 原字段（第 6/7 轮） | 观察续做/重启后不继承旧加时与暂停边界 |
| `timer_extend_followup`（计划） | 模糊加时追问后 30 秒内是否补充明确时长/取消 | `dish`, `idx`, `followup_action`, `wait_sec` | 下一轮评估澄清话术是否有效（本轮只记 `need_duration` 事件） |
| `timer_snooze_chain`（计划） | 同一计时连续 snooze 次数与总延长秒数 | `dish`, `idx`, `snooze_count`, `total_added_sec` | 下一轮评估是否需要在连续 snooze 多次后建议检查火候（本轮不拦截） |

## 本轮验证

- 新测试：`tests/test_cro_sota_timer_extend_round9.py` → **53 passed**（0.35s）。
  - 覆盖：19 条明确时长口令（含两分半/一分半钟/1分30秒/半分钟/中文数字/自然从句）解析精确秒数与 `classify_intent=cook_cmd`；10 条模糊口令只返回 vague；31 分钟标记 too_long 不截断；否定句 `negated` 且回「计时先不动」，裸暂停/继续/我回来了不劫持；运行中加时顺延截止时刻（300s 跑到 100s 加 60s → 360s 才响一次且播报 6 分钟）；多次加时累加；1.2s 同短语防抖、1.2s 后再加成功；暂停中加时保持 paused、冻结剩余加长、长暂停 stale 提醒、恢复后按加长剩余到点；fired/due/idle 三态 snooze 与有效时长播报；无计时步临时计时、不改菜谱、到点播报「临时加时」、不持久化；模糊/超长/非法/未开始/完成诚实拒绝；next/switch/undo/rearm/start 清旧加时覆盖、重做按原始时长；快照不写 extra/override、恢复 idle 并按原始时长 rearm；状态播报加时剩余；VoiceFlow 未开做诚实、运行/暂停/响后全链路、模糊与否定、无计时步 ad_hoc；UI 未开做 `cook_timer_extend not_cooking`、运行/暂停加时事件与 `cook/timer_extend` 审计、临时计时事件与 `meta.ad_hoc`。
- 相关回归（做菜/语音/板端/时间感知/暂停计时）：`tests/test_cro_sota_timer_extend_round9.py tests/test_cro_sota_timer_pause_round8.py tests/test_cro_sota_temporal_round7.py tests/test_cooking.py tests/test_voice_flow.py tests/test_board_ui.py` → **166 passed**（8.30s）。
- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1744 passed, 47 skipped**（2026-12-22，135.14s）。collection 前复用已在运行的本地 vlm（MiniCPM-V :8081），voice 按需拉起后自动释放；本轮用例纯单测、不调用远端模型。

## 下一步（7 天 / 30 天）

- **7 天**：在板端/模拟器走「第 1 步计时运行中 → 说『再加1分钟』核对剩余顺延且到点只响一次 → 暂停计时后说『再等30秒』核对仍是已暂停、继续后按加长剩余走 → 到点响后说『再等2分钟』核对 2 分钟后只再响一次且播报 2 分钟 → 无计时步骤说『再煮2分钟』核对临时计时与到点播报，重启确认消失 → 说『再等一会儿』核对只追问不猜 → 说『再等31分钟』核对拒绝 → 说『不要加时』核对计时不动 → 说『等一下/暂停/继续』核对旧语义 → 切步/重做/重启核对按原始时长计满」；核对 `ui_events.jsonl` / `audit.jsonl` 的 `cook_timer_extend` 与 `cook/timer_extend`；量测 640×480 计时 chip 与 TTS 口播长度；把本轮单测在 dev mimic + 实机扬声器/麦克风各跑一遍。
- **30 天**：在真实样本上比较模糊澄清话术（带示例 vs 不带示例）对补时长成功率的影响（顺序上线，不偷看）；补 `timer_extend_followup` / `timer_snooze_chain` 埋点评估追问有效性与连续 snooze 多次后的火候确认体验；评估 30 分钟上限是否合理（观察 `too_long` 比例与分两次说的完成率）；评估「等一下」归为模糊加时的真实误触发/被接受率；结合第五至八轮偏好/时间感知/暂停计时与本轮加时事件补齐 `L_CRO` 真实基线（仍坚持无数据不编造）。