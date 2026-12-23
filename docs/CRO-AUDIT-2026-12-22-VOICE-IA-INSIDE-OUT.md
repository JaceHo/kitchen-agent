# CRO Audit — 松果CAM KitchenAgent · 语音 / 问AI 信息架构整合 Inside-Out（2026-12-22）

> **2026-12-23 最终执行更新（已落地）**：顶栏删除并列的「问AI」按钮，只保留单一主入口「语音」（手动拾音兜底）；「问AI」保留为语音口令（说「问AI / 实时对话 / 教学模式」直达 Omni）及开放问题自动升级；菜谱页底部「随口说」保留同一路由；后台常驻监听默认开启；无唤醒环境声绝不自动拉起 Omni。下文 12-22 的「描边次级按钮」方案已被本次取代，保留作审计过程记录。

- 日期：2026-12-22（2026-12-23 更新最终 IA）
- 范围：整个 App 的输入/问答入口与主流程（巡检页、菜谱空态/确认/推荐/做菜、Omni 全屏），重点解决「语音」与「问AI」职责重叠。
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test），按 `cro/SKILL.md` 的 ATF / IA / UXO / FTUE / LIFT / 证据分级执行。
- 基准：无真实用户漏斗/留存基线；`L_CRO` 不编造，未知记 N/A。
- 结论先行：**顶栏只保留唯一主入口「语音」，在逻辑层自动分流（本地确定性口令/食材/菜谱上下文 → 未命中的开放问题自动升级 Omni → 显式「问AI」仍是语音口令）；顶栏不再保留并列的「问AI」按钮。**

## 1. Context

- 设备：640×480 边端屏（MaixCAM / 松果CAM），触摸 + 麦克风 + 扬声器。
- 三个与语音相关的入口（修改前）：
  1. 顶栏「语音」（`button_rects()["voice_btn"]`）→ `_voice_capture("voice_btn")`；
  2. 菜谱空/确认态的底部「随口说」（`recipe_voice_btn`）→ 同一个 `_voice_capture`；
  3. 顶栏「问AI」（`omni_btn`，当 `omni_available` 时）→ `_start_omni_session("button")`。
- 逻辑路径：`_handle_manual_text` / `_drain_voice_queue` → 模式/显式问AI/饮食 → `_handle_recipe_voice` → `CookSession` + `recipe_qa` 确定性问答 → 失败才兜底；`OmniMode` 提供生成式实时问答。
- 观察证据：
  - 几何上按钮不重叠（`button_rects()`），重叠发生在**概念/层级**：顶栏「语音」与「问AI」同色同权（均为 `CARD_LIGHT` 底 + `BLUE` 字），用户不知道应该先点哪个。
  - 代码审计发现真实阻断：手动点「语音」说「问AI」时，`_voice_capture` 在 `ui.voice_state="recognizing"` 下调用 `_handle_manual_text`，被 `_start_omni_session` 的 `if ui.voice_state:` 门禁拒绝，报「当前语音输入未结束，稍后再进实时问答」——语音主入口反而无法走通自己的问AI快捷口令。
  - 菜谱做菜中，手动问「这道菜为什么先炒鸡蛋」时确定性 `recipe_qa` 返回「菜谱只写了做法、没写原理；想知道原因可以说『问AI』」——把一次自然提问变成两步（用户还要再说「问AI」）。
  - 空态文案没有解释「相机没认出」的恢复动作；板端日志 59 次 `camera_recognize_start` 中 57 次 `camera_recognized_empty`（96.6%）。

## 2. Record / Observe（板端事件证据，E1）

来源：camai `/maixapp/zaoling/data/ui_events.jsonl`（读取于 2026-12-22，共 1822 行，跨度 1797780228.743–1797950377.547）。

| 事件 | 全量 | 22:00 后窗口 | 读法 |
|---|---:|---:|---|
| `voice_heard` | 1583 | 173 | 常驻监听收到的文本（含环境声；新版本已静默未知） |
| `voice_cook_cmd` | 34 | 21 | 被做菜状态机处理的口令/问答 |
| `voice_input` | 9 | 4 | 手动语音采集；来源 `voice_btn` 8、`recipe_voice_btn` 1 |
| `voice_ai_request` | 0 | 0 | 上一版无此埋点，自动分流效果暂无历史基线 |
| `omni_start` | 3 | 3 | 全部为顶栏按钮触发（历史无 trigger 字段） |
| `omni_ready` | 2 | 2 | 2/3 成功进入 |
| `omni_error` | 2 | 2 | `Wait for session.created before sending media`；`: Busy: ai has been initialized` |
| `omni_fallback_handoff` | 1 | 1 | 发生一次 busy → 官方应用 handoff |
| `camera_recognize_start` | 59 | 9 | 相机识别请求 |
| `camera_recognized_empty` | 57 | 9 | 识别为空占比极高，空态恢复指引是 Activation 漏损点 |
| `page_view` | — | 17 | 不少是在巡检/烹饪/记录间来回切；入口心智尚未稳定 |

限制：这是单机演示/调试日志，不是 A/B 实验数据；没有用户 ID、曝光分母、留存基线，不能计算转化率或统计显著性。

## 3. 结论与 Gate

- `L_CRO`（raw / 归一化）：**N/A（不可计算）**。缺真实漏斗基线；不把单元测试覆盖当作 CRO 提升。
- GATE：**PASS**。
  - 不改安全状态机，不稀释 `warn/unknown/danger` 安全事实；
  - 环境噪声（无唤醒、ambient）**绝不**自动拉起 Omni（有测试护栏）；
  - 自动升级只在**手动点语音**或**显式唤醒词之后**的开放问题上发生，且维持当前做菜步骤不变；
  - 不声称 Omni 会自动开口朗读首问文本：`initial_question` 只进入 system prompt/上下文，实时会话仍需用户开口或候补交互；若 Omni 启动失败，沿用既有可用性提示，不伪造成功。
- 最大损失分项（定性）：**Activation / Experience** — 用户面对两个看起来同样重要的语音入口，提问被确定性层「转介」到另一个入口；空态 96% 识别失败时缺少恢复动作。**Retention** 仍未知。

## 4. 本轮决策与实现（Inside-Out）

### 4.1 IA 决策：单入口自动分流，顶栏不再保留问AI按钮

- **主入口 = 「语音」**（顶栏 `voice_btn` / 菜谱底部 `recipe_voice_btn` 同一路由）：用户只需要说，不需要先判断这是「指令 / 食材 / 菜谱问答 / 开放问题」。
- **分流顺序**（本地确定性优先）：
  1. 模式口令（巡检/烹饪/退出等）；
  2. 显式「问AI / 教学模式」整句锚定口令（含剥唤醒词）；
  3. 停止播报 / 复述 / 相似换菜 / 替代 / 饮食 / 续做 / 偏好 / 计时；
  4. 做菜态 `CookSession`：严格环境声门控 + 菜谱确定性问答（时长/做法/火候/用量/为什么）；
  5. **未命中的开放问题（仅手动或唤醒后）**：`recipe_qa.is_open_question` → 自动 `_start_omni_session("voice_auto", text)`，保持步骤/状态不变，携带 `initial_question` 上下文；
  6. 非开放问题继续原食材增删/确认/推荐流程。
- **顶栏入口（2026-12-23 最终）**：删除 `omni_btn` 及其绘制/点击分支；顶栏只留「语音」（`voice_btn`，手动拾音兜底）。「问AI」保留为语音口令（点「语音」说「问AI / 实时对话 / 教学模式」直接进 Omni）与开放问题自动升级；菜谱底部「随口说」保留同一套路由。后台常驻监听保持默认开启；环境噪声/无唤醒时绝不自动拉起 Omni。
- **确定性问答的「转介」收口**：新增 `CookSession.handle(..., suppress_ai_deferral=...)`。当上层已判定为开放问题且 Omni 可用时，若确定性答案只是「菜谱没写……可以说『问AI』」，不再先播这句再让用户重复，直接返回 ignored 交给上层自动升级。没有 Omni 时保持原来的诚实回答。

### 4.2 分层表

| 层 | 位置 | 职责 | 对外效果 |
|---|---|---|---|
| L0 意图判定 | `kitchen/recipe_qa.py::is_open_question`、`is_explicit_ai_request` | 区分噪声/显式口令/开放问题；窄正则，放行「还有西红柿吗」等食材口述 | 供 L1/L2 调用，无硬件依赖 |
| L1 对话状态机 | `kitchen/cooking.py::CookSession.handle(suppress_ai_deferral=...)` | 本地确定性优先；被上层标记可升级时抑制「请问AI」退化播报，不改变步进/计时 | 返回 ignored/qa/command，不直接拉模型 |
| L2 板端路由/外显 | `kitchen/board_ui.py`：`_voice_capture`、`_handle_manual_text`、`_handle_recipe_voice`、`_drain_voice_queue`、`_start_omni_session`、`_draw_topbar`、`_render_voice` | 修正 `voice_busy` 阻断；手动/唤醒开放问题自动升级；两页提示文案解释分流；顶栏只留「语音」单入口；空态失败恢复指引 | 屏幕/TTS/事件账本一致性 |
| L3 生成式会话 | `kitchen/omni_realtime.py::build_system_prompt` | 注入 `initial_question`（截断 160 字）与菜谱上下文；不承诺文本首问自动触发语音回答 | Omni system prompt |

### 4.3 关键文件与符号

- `kitchen/recipe_qa.py`：`_OPEN_Q_RE`、`is_open_question(text)`。
- `kitchen/cooking.py`：`CookSession.handle(..., suppress_ai_deferral=False)`。
- `kitchen/omni_realtime.py`：`build_system_prompt()` 读取 `ctx["initial_question"]`。
- `kitchen/board_ui.py`：
  - `_voice_capture`：`listen_fn` 返回后先退出 `voice_state`，修复手动语音说「问AI」被 `voice_busy` 拦下的缺陷；
  - `_handle_recipe_voice`：做菜态 `_auto_ai` + `_auto_ai` 非做菜态自动升级，`_drain_voice_queue` 不受影响（无唤醒 ambient 不自动）；
  - `_handle_manual_text`：巡检页开放问题同样自动升级，不再掉入「没听出模式」；
  - `_start_omni_session`：支持 `voice_auto`，`ctx["initial_question"]`、状态文案、事件字段 `has_initial_question`；
  - `_draw_topbar`：顶栏删除「问AI」并列按钮，只保留「语音」单入口；`_render_voice`：提示「口令 / 食材本地处理；开放问题转问 AI」；
  - 菜谱空态新增「没认出：靠近/换角度，或手机补图」并保留「开饭」可发现性。

## 5. SOTA 对照

| 能力 | SOTA 边端语音基线 | 修改前 | 修改后 | 证据等级 | 诚实边界 |
|---|---|---|---|---|---|
| 单入口意图路由 | 用户只需说，系统本地优先、失败升级 | 语音/问AI 两个同权按钮，开放问题常常兜底「没听出食材」 | 顶栏只留「语音」；确定性优先；显式问AI口令与开放问题自动升级 Omni（带上下文） | E2 | 只有手动/唤醒才升级，环境噪声永不触发 |
| 环境噪声抑制 | 未知噪声沉默，不打断 | 上一轮已 silence ambient；但提示未告知用户 | 保持沉默 + 显式提示「开放问题自动转问AI」；有噪声语料回归 | E2 | 真实厨房噪声/Wake 误唤醒率未测 |
| 确定性转介收口 | 不要求用户换入口重复一遍 | 菜谱没写原理/克数/火候时回「可以说问AI」 | Omni 可用时抑制退化作答并直接升级；无 Omni 时保留诚实回答 | E2 | 依赖 Omni 可用且已配置；启动失败仍给出不可用提示 |
| 显式快捷入口 | 保留直达，不抢主动线 | 问AI 与语音同样式 | 顶栏不再放第二按钮；「问AI」保留为语音口令，开放问题自动升级 | E2 | 菜谱页底部保留「随口说」同路由 |
| 识别失败恢复 | 失败点给可执行下一步 | 空态未解释没认出后怎么办 | 空态加「靠近/换角度，或手机补图」，保留补图/随口说入口 | E2 | 未改变 VLM 识别率（57/59 empty 是模型/采集问题） |
| 首问上下文 | 升级时带上刚才的问题 | 显式问AI 仅带菜谱上下文，无 `initial_question` | `ctx["initial_question"]` 写入 prompt；事件记录 `has_initial_question` | E2 | **未验证**实时模型会主动用文本首问作答；当前协议只发 system_prompt，无文本输入通道；文案未承诺自动朗读 |

## 6. IA 与首屏检查

- **一个主输入**：顶栏只保留「语音」（实底 `CARD_LIGHT`），不再有「问AI」并列按钮；底部「随口说」沿用同一 `_voice_capture`，语义统一为“说食材/口令/问题都行”。
- **分组/命名**：顶栏热区只保留 `voice_btn`（`recipe_voice_btn` 保留）；`omni_btn` 已删除。UI 文案用「语音」「随口说」，听写态提示「口令 / 食材本地处理；开放问题转问 AI」。
- **首屏 5 秒定位**：不新增页面/弹窗；空态仍是「手机补图」「随口说」双入口 + 相机识别提示；推荐态主 CTA 仍是「开始教学」，未被抢走。
- **术语歧义（已知，P2）**：按钮「开始教学」= 开始分步做菜；语音口令「教学模式」= 进入 Omni 问答（显式问AI别名，测试已锁定）。未删除别名，后续若要改需同步 `recipe_qa` 与测试。
- **几何检查**：顶栏移除 `omni_btn` 后无新增热区/遮挡；`voice_btn` 仍 ≥44×44，复盘页继续隐藏语音入口。

## 7. 漏斗快照（方向性，非统计显著）

| 阶段 | 指标 | 当前值 | 证据 | 问题 |
|---|---|---|---|---|
| 到达/首屏 | 语音入口是否唯一主入口 | 代码已落实（E2） | `board_ui.py::_draw_topbar`；测试 `test_recipe_voice_is_primary_entry_and_omni_is_outlined_secondary` | 历史事件无版本对比 |
| Activation | 手动语音→开放问题是否一次到达 AI | 代码已落实（E2）；历史 `voice_ai_request=0` 因无埋点 | `test_ui_manual_open_question_in_cooking_auto_routes_to_omni_without_repair`、`test_ui_manual_voice_ai_aliases_start_omni_without_voice_busy` | 需部署后看 `voice_ai_request` / `omni_start(trigger=voice_auto)` |
| Activation | 相机识别有效率 | 历史 57/59 为空（E1） | 板端 `ui_events.jsonl` | 未解决识别率；空态新增恢复指引 |
| Experience | 手动语音说「问AI」被错误拦截 | 已修复（E2） | `_voice_capture` 结束录音即清 `voice_state`；新测试 | 需真机复验 |
| Retention | 多轮使用/回访 | 未知（无基线） | — | 后续按 `return_visit` 计划埋点 |
| Conversion/Referral/Reactivation | N/A | — | 无付费、不做强制分享/外部召回 |

## 8. Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 手动语音请求 1 次内到达正确能力（本地或 AI） | 未知；代码覆盖自动路由与 voice_busy 修复 | 未知 | 0.375 | N/A | E2 |
| Retention | 跨模式对话连续、无需记入口 | 未知；代码保持步骤/上下文并带首问 | 未知 | 0.375 | N/A | E2 |
| Experience | 无意义转介/被门禁拒绝/噪声打扰趋近 0 | 用户实测未知；确定性转介已收口、噪声有测试护栏 | N/A | 0.25 | N/A | E2 |
| Conversion | N/A | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## 9. Top 问题与落地状态

| P | 问题 | 证据 | 等级 | 本轮改法 | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|
| P0 | 手动点「语音」说「问AI」会被 `voice_busy` 拦下，语音主入口走不通自己的快捷口令 | `_voice_capture` 在 `voice_state="recognizing"` 下路由；`_start_omni_session` 直接拒绝 | E2（代码路径+新回归） | `listen_fn` 返回后先清 `ui.voice_state` 再 `_handle_manual_text`；新增回归测试 | 语音入口→Omni 启动成功率 | 不影响录音中状态展示/结束清理 | `test_ui_manual_voice_ai_aliases_start_omni_without_voice_busy` |
| P1 | 「语音」与「问AI」同权同色，信息架构冲突 | `_draw_topbar` 旧样式；板端 3 次 Omni 全为按钮启动、2 次 error | E1/E2 | 顶栏删除「问AI」按钮，只保留「语音」；「问AI」改语音口令/开放问题自动升级；听写提示说明分流 | 入口选择耗时/误点率 | 语音按钮 ≥44px；无唤醒不自动拉起 Omni | `test_recipe_voice_is_primary_entry_and_no_topbar_ai_button`、`test_ui_single_voice_entry_and_active_layout` |
| P1 | 做菜中手动问「为什么/放多少」被确定性层回「可以说问AI」，要用户重复一遍 | `recipe_qa` 退化分支；新测试捕获 `qa=True` 截断 | E2 | `_auto_ai` + `suppress_ai_deferral`：Omni 可用时自动升级并带 `initial_question`；无 Omni 保留原回答 | 开放问题一次升级率 | 环境噪声（无唤醒）不升级；步骤不前进；不先播“没听懂” | `test_ui_manual_open_question_in_cooking_auto_routes_to_omni_without_repair`、`test_ui_ambient_open_question_without_wake_never_auto_starts_omni` |
| P1 | 相机识别 96.6% 为空，空态没有恢复动作 | 板端 57/59 empty；空态旧 4 行无“没认出”指引 | E1/E2 | 空态新增「没认出：靠近/换角度，或手机补图」；保留「开饭」可发现性 | 空态→补图/随口说点击率 | 不改变安全/确认门；保留所有旧测试文案 | `test_nutrition_ui_integration::test_empty_recipe_home_mentions_kai_fan_discoverability`、`test_cro_v5` |
| P2 | 「开始教学」按钮与「教学模式」口令同词不同义 | `board_ui.py` 主 CTA；`recipe_qa._AI_CORE_RE` 别名；测试锁定两者 | E2 | 本轮不改（避免破坏上一轮显式问AI别名与测试）；通过问AI次级层级与提示降低误读 | 术语误解率（待访谈/实验） | 后续改需同步测试与文档 | 文档记录，待下一轮决策 |
| P1（运行时） | Omni 真实会话有 `Wait for session.created` / `Busy: ai has been initialized` 失败 | 板端 `omni_error` 2 条 + fallback 1 条 | E1 | 非 UI 改动可根治；本轮未改音频/官方应用生命周期，保留 handoff 与错误提示 | Omni 首次进入成功率 | 不掩盖错误类名/不伪造 ready | 需真机部署后复测 `omni_ready/omni_start` |

## 10. 数据质量与实验有效性

- **事件 QA**：
  - 新增/补齐字段：`voice_ai_request.trigger`（`auto` / `explicit`）；`omni_start.trigger="voice_auto"`、`has_initial_question`；`omni_unavailable/omni_blocked` 的 `trigger` 可为 `voice_auto`。
  - 旧日志 `voice_ai_request=0`、`omni_start.trigger=None` 说明历史版本没有该埋点，不能拿旧日志算自动分流率。
  - 事件互斥：自动升级路径不写 `voice_cook_cmd(ignored=True)` 与 `voice_ignored_noise`，避免同一句既算噪声又算 AI 请求；无唤醒 ambient 仍只写 ignored/noise。
- **条件成功率**：开放问题自动升级率的分母应是“手动/唤醒开放问题且 Omni 配置可用”，当前日志只需部署后过滤 `voice_ai_request.trigger=auto` 与 `omni_start.trigger=voice_auto`；不可用环境要单列分母。
- **噪声护栏**：`BOARD_NOISE_CORPUS` 与新增无唤醒开放问题回归必须保持 0 次 Omni 启动；否则视为 P0 回归。
- **未验证项**：真实板端麦克风拾音、Omni `initial_question` 是否带来更好首轮回答、用户对“单语音入口”的感知、开始教学/教学模式术语混淆程度。均需真机与真实用户验证，不编造。
- **SRM/Power/MDE**：无随机分流与样本量计算；演示/家庭单机先做 before/after 顺序观察，不宣称显著。

## 11. 实验计划（下一轮上线后）

- A/B：A = 上一版（两入口并列）；B = 本轮（顶栏只留「语音」单入口 + 显式语音口令/开放问题自动升级 + 退化转介收口 + 空态指引）。低风险打包上线，不宣称单触点因果；后续一次只动一个变量（如仅开/关自动升级）。
- 分流：按版本号顺序时间分段；记录页面、来源、演示/家庭场景。
- 样本：14 天或 ≥20 次会话 / ≥10 次手动语音 / ≥5 次开放问题 / ≥5 次 Omni 进入。
- 成功阈值（方向性）：
  - 手动语音开放问题 1 轮内进入 Omni 的比例提升（`voice_ai_request(trigger=auto, ok=true)` / 手动语音中开放问题数）；
  - 手动语音说「问AI」零 `voice_busy` 拦截；
  - 空态「手机补图/随口说」点击率提升；
  - 护栏：无唤醒环境声 `omni_start` = 0；`voice_ignored_noise` 不下降（仍在静默）；做菜步骤不被问题推进；安全态不变；不出现 `voice_busy` 误拦。

## 12. 埋点计划

| 事件 | 触发 | 关键属性 | 用途 | 状态 |
|---|---|---|---|---|
| `voice_ai_request` | 手动/显式/唤醒语音请求问AI | `text`, `source`, `trigger`(`auto`/`explicit`), `ok` | 自动升级转化、来源归因 | 本轮已实现（新增 `trigger`；旧版已有显式事件） |
| `omni_start` | Omni 会话启动成功/handoff | `mode`, `trigger`(`voice`/`voice_auto`；历史日志含 `button`), `has_initial_question`, `text` | 入口分流结构、首问上下文覆盖率 | 本轮扩展 |
| `omni_blocked` | 巡检/语音占用等拦截 | `reason`, `trigger` | 识别 voice_busy/巡检冲突流失 | 本轮扩展 trigger 值 |
| `voice_ignored_noise` | ambient 未知/空文本 | `text`, `source`, `idx` | 噪声静默率/护栏 | 已有 |
| `voice_input` | 手动语音采集结束 | `ms`, `source` | 手动语音使用量与入口来源 | 已有 |
| `camera_recognized_empty` | 相机识别为空 | — | 空态漏损基线 | 已有 |
| `empty_state_recovery_click`（计划） | 空态 3s 内点手机补图/随口说 | `source`, `camera_empty_seen` | 量空态恢复指引转化 | 计划 |
| `open_question_exposure`（计划） | 手动/唤醒开放问题被识别 | `source`, `context`, `auto_started` | 算自动升级率的分母 | 计划 |
| `return_visit`（延续前轮计划） | 跨自然日进入主界面 | `days_since_last`, `page` | D1/D7 回访 | 计划 |

## 13. 验证（Implement / Test）

- 定向：`tests/test_recipe_voice_sota_p0_p1.py` — **19 passed**（含新增：开放问题窄正则与 `initial_question` prompt、做菜态手动开放问题自动升级且不推进步骤不播“没听懂”、无唤醒环境声不启动 Omni、单语音入口/顶栏无问AI按钮、手动语音说问AI 不被 `voice_busy` 拦截）。
- 2026-12-23 单入口最终更新后全量 mimic 回归：**1882 passed, 53 skipped in 159.90s**；真声学定向复验（C4/C5/D5/H4：单入口开放问题进 Omni、慢巡检拦截、异常恢复、真语音切页）— **4 passed**（C5 17.22s；C4+D5+H4 31.60s）。
- 2026-12-23 定向回归记录：`tests/test_omni_realtime.py`、`tests/test_recipe_voice_sota_p0_p1.py`、`tests/test_ui_voice_omni_angles.py`、`tests/test_board_ui.py`、`tests/test_audit_review.py` — **97 passed in 33.48s**；`tests/test_current_hardware_angles.py`、`tests/test_hardware_dev_angles.py`、`tests/test_cook_natural_voice_round10.py`、`tests/test_omni_initial_question_round11.py`、`tests/test_dev_mimic_full.py` — **32 passed, 19 skipped in 14.51s**（dev mimic；硬件声学用例按 env 跳过）。
- 相关 UI/CRO：`tests/test_cro_v5.py`、`tests/test_nutrition_ui_integration.py::test_empty_recipe_home_mentions_kai_fan_discoverability` 通过。
- 全量 pytest：**1789 passed, 53 skipped in 130.30s**。中途唯一失败是空态文案去掉「开饭」被 `test_empty_recipe_home_mentions_kai_fan_discoverability` 拦住；已补回该行并保留「没认出」恢复指引，复跑通过。
- 最终小补丁（推荐态显式唤醒开放问题自动分流）后定向回归：`tests/test_recipe_voice_sota_p0_p1.py`、`tests/test_board_ui.py`、`tests/test_ui_voice_omni_angles.py` — **65 passed in 24.80s**。

## 14. 已知限制与下一步

1. **真机复测**：需部署到 camai 后用真实按钮/麦克风验证 `voice_btn` 说「问AI」不再被拦、开放问题进入 Omni 的时延与 UI 状态、退出 Omni 后做菜步骤/计时仍续接。
2. **Omni 运行时稳定性**：`Wait for session.created` / `Busy: ai has been initialized` 属于会话/音频/官方应用生命周期问题；本轮只做 UI/路由层，不宣称已修复。
3. **首问语音化**：当前 Omni 协议无文本首问输入；`initial_question` 只注入 system prompt。若要让模型主动开口回答，需要协议层支持文本首轮或由 UI 在 ready 后用 TTS 代问（需 AEC/打断设计），不在本次范围。
4. **术语**：「开始教学」vs「教学模式」留待下一轮决策与回归成本评估。
5. **相机识别率**：57/59 为空是比 UI 文案更大的 Activation 漏损，建议独立排查镜头/对焦/食材摆放/VLM mock/真模型链路。