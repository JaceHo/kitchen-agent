# 统一 Harness、经验记忆与按需视觉验证（边缘厨房 Agent）

> 状态：dev 已实现并通过全量测试；板端部署与真机验收见文末「验证边界」。
> 定位：在既有确定性逻辑（安全状态机、菜谱检索、饮食粗估、语音口令）外包一层薄薄的 KitchenAgentHarness，不推翻原有实现，不引入向量库、不新增云端依赖。

## 1. 为什么补这三层

KitchenAgent 的差异不是「会聊天」，而是把 **灶台安全状态机 + 厨房多模态感知 + 家庭饮食记忆** 串成可解释、可降级、可审计、可删除的本地闭环。补三层后，架构从「若干功能模块」变成可指认的 Agent Harness：

| 层 | 作用 | 对应 SOTA 实践 |
|---|---|---|
| `KitchenAgentHarness` | 统一 `SessionContext` + 动作注册表 + `observe → decide → act → verify → remember` | 显式 harness / 状态与动作边界 |
| `ExperienceMemory` | 从已有饮食/审计日志派生 append-only 经验摘要 | experiential memory（不依赖向量库） |
| `SelectiveVisualVerifier` | 只在步骤切换、用户说完成、风险状态变化时按需调用 VLM | selective verifier + 状态机，控制边缘成本 |

## 2. 统一 Harness（`kitchen/agent_harness.py`）

- **SessionContext**：页面/模式/当前风险/告警确认态/当前菜与步骤/食材池/待确认记账/家庭档案/今日粗估/忌口偏好/经验摘要。支持 `to_dict()` / `from_any()`，便于事件回放与测试。
- **动作注册表**：`start_cook`、`cook_next`、`log_meal`、`gap_recommend`、`acknowledge_alert`、`verify_visual`、`remember_experience`。统一 `dispatch(name, payload)` 返回 `{ok, action, result, error}`；未绑定动作返回 `skipped/executed=false/reason=unbound_action`，未知动作返回 `unknown_action`。
- **按页面/模式裁剪动作**：`ActionRegistry.describe(names=[...])` 只返回当前动作 schema；`KitchenAgentHarness.available_actions(context)` 做确定性裁剪——菜谱页未开做暴露 `start_cook/log_meal/gap_recommend`，做菜中收起 `start_cook` 并暴露 `cook_next`，巡逻页只有告警/`warn`/`danger`/`unknown` 才暴露 `acknowledge_alert`；`verify_visual/remember_experience` 作为内部动作不暴露给语音/LLM 提示词。`harness_ready` / `harness_cycle` 事件记录 `public_actions`、`available_actions` 与 `action_views`，这是「按需加载工具 schema」在确定性边缘 Agent 上的轻量落点，不引入动态加载框架。
- **单轮循环**：`observe → decide → act → 重新 observe → verify → remember`。`decide` 仅在事件属于 `step_change | user_done | risk_change` 时产生 `verify_visual`；仅在饮食/偏好/档案/告警/风险变化事件产生 `remember_experience`。
- **诚实语义**：`verify` 对未检查（`checked=False`）、`skipped/error/pending` 或 `scheduled/no_frame` 不宣称已确认；`mismatch/unknown/action_failed` 以 `issues` 暴露，不静默吞掉。
- **边界**：Harness 不负责重写业务逻辑；板端 UI 把按钮、语音、巡检、饮食/偏好变化映射为事件，业务动作仍调用原 `cook_next()`、`diet_ctrl.handle()`、`acknowledge()`，失败才走原有 fallback。

## 3. 四类记忆的职责

| 记忆类型 | 文件/载体 | 内容 | 生命周期 |
|---|---|---|---|
| factual（事实偏好） | `PreferenceMemory` / `resume.json`、`diet_profile.json` | 忌口、家庭营养档案 | 跨轮/跨重启 |
| working（工作态） | `SessionContext`、`CookSession` | 当前页面/菜/步骤/待确认记账 | 当前会话/续做 |
| episodic（经历） | `diet_log.jsonl`、`experience_log.jsonl` | 饮食历史、经验快照 | 饮食默认 30 天滚动；经验 append-only 可删/可清 |
| procedural（程序性） | `recipes.json` | 菜谱、步骤、计时 | 静态本地库 |

### ExperientialMemory（`kitchen/experience_memory.py`）

- 从 `diet_log.jsonl` 派生：近 30 天常做菜（次数/份数/最近日期/`recency_score`）、近 7 天反复出现的营养缺口。
- 从 `audit.jsonl` 派生：偏好变化（**90 天窗口 + 30 天半衰期 `weight`**）、巡检告警与确认统计（`confirmation_rate`，无告警轮次返回 `None`，不编造 0%）。
- **时间衰减 + 轻量剪枝（只剪派生视图）**：常做菜按 **14 天半衰期** 计算 `recency_score`（按日期年龄，同日多次派生结果稳定）并优先按近期加权排序；派生字段设置上限（常做菜 8、缺口 6、偏好变化 8、动作频次 6）。append-only 经验日志与 SHA-256 哈希链**不重写**，仍支持 `remove_last/clear` 显式清理。
- **Action Memory（动作经验）**：从 `audit.jsonl` + `ui_events.jsonl`（大文件按末尾 512KB 滚动读取）派生紧凑 `action_stats`：
  - `common_servings`：常用份数/均值/样本数（来自已确认饮食记录）；
  - `step_advance`：步骤推进/完成/重做/续做次数及按钮/语音来源计数；
  - `action_counts`：`select.switch_dish`（换菜）、`diet.correct`（改份数）等 Top 6 动作频次；
  - `voice_commands`：语音动作成功/失败/空识别计数与成功率。
  只存聚合计数，**不存音频、原文或照片**；对齐移动端 Profile（家庭档案/偏好）/ Experience（饮食历史/经验快照）/ Action（动作经验）三类轻量记忆。
- 对比上一快照生成偏好增量（新增/移除避免项），避免把旧偏好当当前偏好。
- **只追加**：仅在摘要变化时向 `experience_log.jsonl` 追加 `experience_snapshot`；复用 `audit_log.append_audit` 的 SHA-256 哈希链，文件权限 `0600`。
- **可解释/可删除**：`remove_last()` 删除最近快照；`clear()` 只清经验摘要，不动饮食日志/审计/档案；`latest(strict=True)` 遇到坏链拒读而非使用旧摘要；`refresh()` 遇坏链抛 `experience_chain_broken`。
- **隐私**：只存菜名、份数、缺口键与聚合统计；不存照片、音频或自由文本原文。
- **语音控制**：`我的饮食习惯 / 常吃什么 / 最近口味变化 / 提醒确认率 / 清空经验记录` 等由 `diet_dialogue` 路由；窄经验口令优先于宽「菜谱模式」切页，避免「常吃什么」被吞；经验回复会在有数据时补充「常用2人份 / 步骤按钮x/语音y / 换菜n次 / 语音成功x/y」等紧凑口径。

## 4. 按需视觉步骤验证（`kitchen/visual_verify.py` + `board_ui.py`）

- **只在三类事件触发**：`step_change`（步骤切换）、`user_done`（用户说完成/按钮推进到完成）、`risk_change`（巡检风险等级变化）。主循环不持续调用 VLM。
- **冷却与单飞**：`SelectiveVisualVerifier` 支持 `min_interval`、`_busy` 单飞、同 key 去重；板端 UI 对步骤验证再加一层前端节流（默认 45s），风险变化不受步骤冷却限制。
- **异步不阻塞**：`board_ui` 默认 `visual_verify_async=True`，后台 daemon 线程执行视觉调用，主循环继续刷新预览/处理触摸，并每轮 `_drain_visual_verify_results()` 收回结果；`visual_verify_async=False` 用于确定性测试。
- **适配本地模型**：提示词要求 JSON-only；解析先走 `parse_json_loose`，再取最后含答案键对象；缺帧/非法 trigger/模型空返回/坏 JSON 均返回 `skipped` 或 `error`，不抛异常、不伪造确认。
- **板端开关**：`scripts/board_run.py` 默认注入真实 `verify_step/verify_risk`；设置环境变量 `KITCHEN_VISUAL_VERIFY=0` 可关闭所有视觉复核。
- **可审计**：每次 checked/error 结果写 `ui_events.visual_verify` 与 SHA-256 审计链（`cook/verify` 或 `patrol/verify`）；文档与 UI 写明「画面核对」，不冒充称重或医学判断。

## 5. 非目标与诚实边界

- 不做慢病饮食治疗、减重处方、营养缺乏诊断、精确热量承诺、云端健康档案。
- 营养仍为份量粗估（±30%），非医疗建议；特殊人群遵医嘱。
- 经验摘要只基于本地已有日志，数据少时如实显示「还没有足够的饮食记录」，不编造偏好结论。
- 巡检状态机仍要求同帧包含灶台与人两个目标才会进入时序状态机；缺少目标时维持 `unknown`，不假报 safe。

## 6. dev 验证与复现

```bash
cd ~/code/kitchen-agent
KITCHEN_TEST_HARDWARE=0 pytest tests/test_agent_harness.py tests/test_experience_memory.py tests/test_visual_verify.py -q
KITCHEN_TEST_HARDWARE=0 pytest tests/test_harness_ui_integration.py tests/test_nutrition_memory.py tests/test_nutrition_ui_integration.py tests/test_board_ui.py -q
KITCHEN_TEST_HARDWARE=0 pytest tests/ -q
python3 scripts/claims_lint.py
```

2026-12-22 dev 结果：

- 新增模块单测：`test_agent_harness.py` 11 passed；`test_experience_memory.py` 10 passed；`test_visual_verify.py` 8 passed。
- 新 UI 集成：`test_harness_ui_integration.py` 6 passed（含：语音记账 → 经验查询 → 经验清空生命周期与回复中的 Action Memory 口径；步骤切换/完成触发视觉复核而非每轮；无帧诚实跳过；风险变化只触发一次复核；异步验证不阻塞预览刷新；巡逻页「常吃什么」不被切页吞掉；`harness_cycle` 携带按页面动作视图）。
- 全量回归：`1639 passed, 35 skipped`（本轮增量：时间衰减/90 天偏好/视图截断 3 例 + 按页面动作视图 1 例；改动前基线 `1604 passed, 35 skipped`）。
- `scripts/claims_lint.py`：PASS（14 个对外口径文件已扫描，含本文档）。
- 评测边界：本轮时间为 dev fake 硬件/Mock/确定性数据；时间衰减采用日期差权重（非学习参数）；动作记忆为本地聚合计数，不是用户画像或医疗判断。

### 板端部署冒烟（2026-12-22）

- 已用 `./scripts/deploy_qa.sh --apply` 将提交 `0efd6a5` 部署到松果CAM（`root@10.8.161.1:/maixapp/kitchen-agent`），板端 `compileall` 与新模块 import 通过，`launcher.service` / `kitchen-photo-inbox.service` 均为 active。
- 停止 launcher 后以 `board_run.py --ui --rounds 1 --targets stove,person --no-push --no-voice --no-omni` 冒烟（真实 MAP 一轮）：退出码 0，640×480 巡检渲染正常；`/tmp/ui_events.jsonl` 出现 `diet_loaded(chain_ok=true)`、`experience_loaded(chain_ok=true)`、`harness_ready(loop=observe/decide/act/verify/remember, actions=7, has_verifier=true, has_experience=true, visual_async=true)`；因本轮没有步骤切换或风险等级变化，`visual_verify` 调用数为 0（符合按需触发预期）。冒烟后已重新启动 launcher 并确认 active。

### 验证边界

- 以上 Mac dev 结果为 fake 硬件/Mock 视觉函数验证；板端只完成部署冒烟（启动接线 + 一轮真实巡检），**尚未**在真机麦克风/TTS 上复验语音经验查询/清空，也尚未在板端触发真实的 VLM 步骤/风险复核（需构造步骤切换或风险变化，会走 MAP 调用）。
- 未引入向量库、未新增云端依赖；经验/饮食/审计均落本地文件并支持清空。
