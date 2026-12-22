# CRO Audit — 松果CAM KitchenAgent · 社交化交互（Socialized Interaction）

- 日期：2026-12-22
- 范围：板端语音/屏幕交互、每日简报、手机补拍协作页
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 本轮属性：竞赛评审演示前的定向 CRO 修复；无真实线上用户数据

## 结论

- 当前阶段：冷启动（原型 / 竞赛演示 + 家庭试用期），主路径可跑通，但没有真实用户漏斗与留存数据。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实用户基线，按 skill 规则不把未知当 0 损失；定性判断是 Activation 与 Retention 的“交互温度”存在明显漏损风险（E2 代码/测试证据）。
- GATE：**PASS**（无合规硬伤、无强制分享、无隐私违规；安全告警事实与 `warn/unknown` 不报平安的护栏保持）。
- 最大加权损失分项：Activation（语音就绪缺主动开场）与 Retention（做菜完成、每日简报缺奖励/回访钩子）并列；Experience/IA（手机补拍页内部术语）紧随。
- 本轮先做什么：4 个社交触点定向修复（均已落地并补回归）：
  1. 做菜完成态加家人式奖励 + 明天再来的回访钩子（语音与屏上提示条）；
  2. 每日简报保留安全事实，补一句家人式收尾与回访理由；
  3. 语音监听就绪时主动上屏「我在呢，说『今晚吃什么』或『开始巡检』」；
  4. 手机补拍页从「板子/补拍上传」工程口吻改为「家人协作 / 食材本」口吻。
- 预期主指标变化：**社交回应触达率**（到达关键触点的会话中，获得至少 1 次自然语言/温度回应的比例）从“未知/未测”进入可测；代码级社交触点覆盖 `1/5 → 5/5`（此前仅模式切换有确认话术，证据 E2）。用户级提升尚未验证。
- 基线状态：**未知（需补埋点）**。仓库未见真实用户 `data/ui_events.jsonl` 漏斗与 cohort 数据。

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题 |
|---|---|---:|---|---|
| 到达 / 首屏 | 首帧预览出现时间 | 未知（仅代码保证先于 ASR warmup） | `scripts/board_run.py` 启动顺序；`tests/test_live_preview_camera.py` | 已解决“空等 18s”，但语音就绪后原先只有日志/旧状态，没有主动邀请用户开口（本轮修复） |
| Activation / FTUE | 语音就绪后 10s 内首次有效口令率 | 未知（未埋点） | `scripts/board_run.py:54-67,295`；`ui_events.jsonl` 无 `ready_greeting_shown` | 新用户/评委不知道此刻能不能说话、该说什么；本轮用屏上问候降低猜测 |
| Engagement | 开始做菜 → 完成率 | 未知（有 `recipe_start` / `recipe_next(done)` 事件结构） | `kitchen/board_ui.py:2970-2987`；`kitchen/cooking.py:743-747` | 原先最后一步只有“做好了，趁热吃”，缺完成奖励与下一顿回访钩子 |
| Retention | 次日 / 7 日再使用 | 未知（无 cohort） | `kitchen/briefing.py:57-120` | 每日简报是“每日一句话的家人问候”定位，但话术仍偏报表，没有“明天这个点我再来”的回访理由（本轮修复） |
| Conversion / 变现 | 无付费设计 | N/A | 项目为硬件看护助手，本阶段无变现 | 不强行造付费点 |
| Referral / 分享 | 分享闭环 | N/A（不做强制分享） | `docs/PITCH.md` 手机端为异步补位 co-operator | 保持克制：本轮不做诱导分享 / 不新增授权 |
| Reactivation / 回流承接 | 召回后落地承接 | N/A（外部召回属 VIO，本阶段无外部触达） | CRO skill 边界 | 仅做产品内回访钩子（简报/完成态） |

## Loss Breakdown

本阶段无变现/外部召回/分享设计：`conv / ref / react` 记 N/A 并按 skill 规则重归一化权重；所有“实际 x”均为未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 就绪后 ≤10s 内用户知道如何开口并完成首个有效口令 | 未知 | 未知 | 0.375 | N/A | E2 |
| Retention | 完成一顿饭后次日/下次继续使用，或有明确回访理由 | 未知 | 未知 | 0.375 | N/A | E2 |
| Experience | 5 个关键触点的自然社交回应覆盖 100% | 修复前实现覆盖 1/5，用户实测未知 | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造分数）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：板端 640×480 主屏已有「厨房看护」+ 风险卡 + 「立即巡检 / 我在这里 / 切到离家」，入口首屏可见（E2，`tests/test_board_ui.py` 断言按钮集合）；缺的是“语音已就绪、可以开口”的社交邀请——现由 `_greet_ready()` 在 ASR warmup 成功后设置状态栏 + 6 秒高对比 notice（`scripts/board_run.py:54-67,295`）。
- **核心入口是否全部首屏可见**：是。巡检与烹饪 Tab、巡检主操作均首屏可见；手机补拍页主 CTA 单一大按钮「上传照片」保持。
- **命名 / 分类 / 层级问题**：手机补拍站原先用「松果 CAM · 手机补图 / 补拍上传 / 板子收图状态 / 已传到板子，还差一步」等内部工程口吻，不符合家庭协作者的“给家人帮忙”心智。现改为「家人协作 / 帮忙补张照片 / 家里的食材本 / 收到啦，谢谢你」（`kitchen/photo_inbox.py:143-185,313-347`）。协议与字段（`waiting` / `waiting_rows` / `pending`）不动。
- **排序 / 推荐 / 回访入口**：菜谱保持确认后才推荐，不新增干扰；回访入口落在两个高频时刻：做菜完成语音追加“明天想吃什么，再来叫我”（`kitchen/cooking.py:744-745`），每日简报收尾加“明天这个点我再来报平安”（`kitchen/briefing.py:118-122`）。
- **证据**：代码行 + 回归测试 `tests/test_cro_social_v8.py`（6 例）、`tests/test_board_ui.py`、`tests/test_cro_v4.py` / `v6` / `v7`、`tests/test_temporal.py`。

## Top 问题（按优先级）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 做菜完成态只有功能通告，缺奖励与回访钩子 | `kitchen/cooking.py:743-747`；`kitchen/board_ui.py:466-467,2153,2237` | E2 | 温暖完成反馈提升一顿饭的满足感与下一顿再打开意愿（Hook：Reward → Investment） | 语音保留「做好了，趁热吃」并追加「今天也辛苦啦，慢慢享用；明天想吃什么，再来叫我」；屏上状态改「完成 · 开饭啦」+ 4s `COOK_DONE_NOTICE` 提示条 | 社交回应触达率；做菜完成→次日再来 | 安全事实子串、完成态幂等、TTS/语音队列不阻塞 | `test_cook_done_voice_has_social_reward_and_return_hook`、`test_cook_done_ui_sets_social_status_and_notice`、`test_cook_done_via_voice_sets_social_notice` |
| P1 | 每日简报定位“家人问候”，实际像报表，缺留存理由 | `kitchen/briefing.py:57-120` | E2 | 家人式收尾 + 明确下次报平安时间点提升简报打开与回访意愿 | 所有分支保留安全事实与风险词，仅追加一句家人式收尾；`warn/unknown` 仍绝不出现「一切正常」 | 每日简报触达→次日回访 | `warn/unknown` 不报平安、`danger` 优先、空记录屏幕文案不变 | `test_briefing_social_signoffs_preserve_safety_facts` + 既有 briefing/feast 测试 |
| P1 | 语音监听就绪后无主动开场，首次开口靠猜 | `scripts/board_run.py:54-67,286-295` | E2 | 明确的「我在呢 + 两个高频口令」降低首次语音激活门槛 | warmup 成功后 `_greet_ready(ui)`：状态栏 + 6s notice；warmup 失败不假报 | 就绪→首次有效口令耗时/比例 | 屏上渲染失败不拦主循环；失败路径不显示「我在呢」 | `test_board_run_ready_greeting_sets_status_notice_and_renders` |
| P1 | 手机补拍页内部工程术语，家属协作语气不足 | `kitchen/photo_inbox.py:143-185,313-347`；旧断言 `tests/test_cro_v4/6/7.py` | E2 | 家属能看懂“拍一张→传给我→回板子收下”，减少补拍放弃与误操作 | 页面标题/步骤/完成态/状态卡/空态全部改为家人协作口吻；不改 `waiting/pending` 协议与上传契约 | 手机补拍上传完成率 → 板端收图率 | 原有上传协议、DOM 安全、`waiting_rows`、技术计数折叠区保留 | 更新 v4/v6/v7 文案断言 + `test_phone_upload_page_speaks_as_family_collaborator_not_internal_tool` |
| P2 | 社交触点缺独立曝光埋点，无法算条件成功率 | `ui_events.jsonl` 已有 `page_view` / `voice_mode_switch` / `recipe_next(done)`，但无 `ready_greeting_shown`、无手机页 view/shared 事件 | E2 | 无曝光的触点在漏斗里会被当成“没发生” | 见下方埋点计划；本轮先落 UI/语音，曝光事件列入 7 天 | 条件成功率 / 社交回应触达率 | 事件只触发一次、不阻塞主循环 | QA 脚本核对 JSONL 分母分子 |

> 刻意不做：巡检 raw 告警词「风险danger」不做柔化（安全告警优先且大量既有证据断言依赖）；不做强制分享/邀请解锁；不新增手机主交互（保持设备在场零手机）。

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：板端 `ui_events.jsonl` 由本地 JSONL 追加，已有 `voice_mode_switch`、`recipe_next(done)`、`voice_cook_cmd(done)` 等事件可复算部分漏斗；但无用户 ID / 设备 cohort，且当前仓库无实际线上日志。手机补拍侧只有 `photo_events.jsonl`（服务端上传/消费），无页面曝光事件。
- **条件成功率与无条件成功率**：当前均未知；需先用 `ready_greeting_shown` 作分母、首个 `voice_heard`/`voice_input` 作分子建立“就绪→首个有效语音”条件成功率，同时保留无条件总成功量。
- **SRM / Power / MDE**：无法计算。单台板端、家庭试用/竞赛演示样本不足，不做 A/B 分流；按 skill 小流量规则采用**顺序上线 + 分阶段 before/after**，不宣称统计显著。
- **新奇效应 / 分群异质性**：演示现场可能因评委在场抬高语音使用率；家庭成员（主厨/家属）与首次观看者需分开记录 source / user_type（下一轮埋点补充）。

## 实验计划

- **版本 A / B**：A = 本轮前（完成态/简报/就绪/手机页旧文案，历史基线）；B = 本轮后（4 触点社交化）。注意：为控制评审前风险，4 个低风险文案/提示改动打包上线，**不把整体前后差异归因到单个触点**；下一轮若做正式实验，一次只改一个变量（例如只切换完成态语音尾句）。
- **分流方式**：不做随机分流（样本不足且会破坏固定交互预期）；按时间分段 before/after，记录版本号与演示/家庭来源。
- **观察周期与样本**：建议 14 天或至少 20 次真实/演练会话（含 ≥5 次完整做菜到完成）；先建基线，再按实测方差估 MDE 与样本量（目标 power ≥80%）。
- **成功阈值 / 护栏**：方向性标准——语音就绪后 10s 内首个有效口令触达率上升、完成一顿饭后再次启动菜谱比例上升、手机补拍从进入到上传成功率上升；护栏 = 安全事实保留率 100%（warn/unknown 零“一切正常”）、完成态幂等、语音/屏上响应时延不退化、TTS 失败仍有屏上反馈；任一护栏失败立即回退社交尾句。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `ready_greeting_shown` | `_greet_ready(ui)` 成功渲染后，每次启动一次 | `variant`, `ms_since_start`, `voice_ready=true` | 就绪短信曝光分母，算「就绪→首个有效语音」 |
| `social_feedback_shown` | 做菜完成提示条/完成语音、每日简报社交尾句渲染时 | `context`（`cook_done` / `briefing` / `ready`）, `variant` | 社交回应触达率；按触点拆解 |
| `voice_first_command`（可由现有 `voice_heard` 派生） | 就绪后首个非空 `voice_heard` / `voice_input` | `ms_since_ready`, `intent`, `source` | 激活速度与首个口令类型 |
| `phone_page_view` | 手机 `GET /` 成功返回上传页 | `has_token`, `source`, `ts` | 手机补拍漏斗分母（当前只有上传/消费事件） |
| `return_visit` | 跨自然日再次进入主界面/菜谱 | `days_since_last`, `page`, `via` | D1/D7 回访与回访理由有效性 |

- 去重规则：`ready_greeting_shown` 每次进程启动至多 1 次；`social_feedback_shown(context=cook_done)` 每次完成态转变至多 1 次（完成态幂等不重复计数）；手机页 view 每次页面加载 1 次。
- 看板维度：日期、source（演示/家庭/真机）、context、variant；QA 验收：本地 JSONL 实跑断言事件出现 1 次且字段完整，板端真机日志核对 `<voice_callout>` 与屏上 notice 同帧出现。

## 下一步（7 天 / 30 天）

- **7 天**：在 `board_run` / `board_ui` 接 `ready_greeting_shown` 与 `social_feedback_shown` 事件，加 QA 断言；真机走一遍完成态语音+屏上提示条与手机补拍新文案（截图存证）；收集至少 5 场演示/家庭会话建立基线。
- **30 天**：回填 `L_CRO` 实际值；分别测试“完成态回访钩子”与“简报回访钩子”的单变量前后差异；若 D1 回访/再做一顿饭比例无变化，迭代回访文案或增加轻量进度沉淀（如上一顿记录入口），仍不强推分享与外部召回。

## 本轮验证

- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1163 passed, 25 skipped**（2026-12-22）。
- 新增：`tests/test_cro_social_v8.py`（6 例）覆盖完成态语音/UI/语音路径、简报 5 个风险分支、就绪问候与失败降级、手机页新语气与协议保留。
