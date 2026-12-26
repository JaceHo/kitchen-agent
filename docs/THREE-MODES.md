# 灶灵三模式：巡检模式 / 烹饪模式 / 语音模式

> 2026-12-26。三模式是板端前屏（640×480）的产品结构：**巡检模式（灶台哨兵·安全盯防）**、**烹饪模式（灶台私厨·料理教学）**与**语音模式（带上下文的 AI 自由问答）**三种模式并列。语音模式结束后可返回（或空闲自动回到）进入前的巡检/烹饪模式。

## 1. 三种模式各是什么

| 模式 | 角色 | 入口 | 主要界面 |
|---|---|---|---|
| 巡检模式 | 灶台哨兵：按「离开厨房/在家」盯灶台，危险分级喊话/推送 | 顶栏「巡检」；语音「我出门了」/ 定时巡检 | 左：实时台面画面 368×276；右：风险卡、模式、告警、最近记录 |
| 烹饪模式 | 灶台私厨：食材池（管理台/相机/手机补图/口述）→ 推荐 → 分步教学 + 计时 | 顶栏「烹饪」；语音「今天吃什么 / 灶台私厨」 | 左：实时台面画面；右：食材/推荐/步骤卡；底部操作按钮 |
| 语音模式 | 带上下文的 AI 自由问答：结合当前页面、菜品步骤、食材、计时、巡检结果、饮食记忆与最近记录自由提问（不限菜谱） | 顶栏「语音」；语音「问AI / 小灵 + 问题」 | **左：与巡检/烹饪页相同的实时预览**；**右：实时助手栏**（状态、你问、灶灵回答、可问提示、记忆摘要）；底部「返回巡检模式 / 返回烹饪模式」 |

旧版独立的「边做边问 / 问AI（voice moni model）」页面已收敛为语音模式：不再有单独整屏页面，统一在主屏内呈现（左侧实时画面不被替换，右侧栏变成带上下文的 AI 自由问答）。

## 2. 语音模式界面与行为

- **右侧栏**（228px）：
  - `语音模式` + 状态（连接中 / 正在听你说 / 正在回答 / 已打断）；空态提示「带上下文的 AI 自由问答，直接说」；
  - `你问`：本次本地识别/显式提问文本（去掉唤醒词与「问AI」前缀）；语音模式内的后续追问由 Omni 麦克风整句经本地 ASR 回填并实时上屏；
  - 唤醒接续：常驻 ASR 可能把「语音模式，<问题>」拆成两段（先「语音模式。」，1.7–3.0s 后才识别出问题）。ambient 裸唤醒会保留约 3.2s 等待窗，把拆出来的后续问题合并为首问送进 Omni，不再先回「我在，你说」而丢掉问题；超时没有后续才按裸唤醒进入聆听。
  - `灶灵回答`：实时回答文本（最多保留 300 字，按字号档自适应）；
  - 可问提示：按进入前模式生成——
    - 巡检进入：刚才巡检结果怎么样？最近有异常吗？离开厨房是什么模式？
    - 烹饪进入：这一步火候怎么判断？食材不够怎么替换？刚才说了哪些步骤？ / `<当前菜>先做什么？` / 今天吃了什么？
  - 底部 `记得` 摘要：最近一条巡检/烹饪记录、当前菜/步骤或已选菜/食材数、今日饮食摘要；
  - 底部大按钮：`返回巡检模式` 或 `返回烹饪模式`（进入前的模式）。
- **顶栏布局**：巡检 / 烹饪（+ 记录，若有审计；+ 退出）为主 Tab；「语音」是较轻的次级入口，固定在左侧原始位置（`w-472, 4, 112, 44`，浅底蓝字），不排进主 Tab 队列。进入语音模式后沿用进入前主界面标题与顶栏布局，只在原位的「语音」按钮上加高亮（不改字号、不加 `ON` 角标）；可直接点「巡检」「烹饪」切走（切走即结束本次语音会话），点「记录」会先收语音模式再进复盘页，点「退出」与主界面同样二次确认。
- **自动返回**：空闲约 25 秒（`omni_auto_return_sec`，板端 `KITCHEN_OMNI_AUTO_RETURN_SEC` 可调，0 关闭）自动回到进入前的模式并提示「已回到X模式」。
- **上下文与记忆**：进入时组装 `_omni_context()` 交给 `kitchen/omni_realtime.py` 的 system prompt：
  - 当前模式与返回模式 `voice_mode / return_page / page`；
  - 巡检：当前风险、在家/离开状态、最近巡检摘要、当前告警；
  - 烹饪：当前菜、步骤列表/当前步、食材池、本步计时/提醒状态、忌口偏好；
  - 最近 8 条审计记录（巡检/做菜/食材/选菜/饮食）；
  - 今日营养粗估摘要；
  - 最近 6 轮语音问答（`voice_history`，仅存短文本、最多 10 条）。
- **日志埋点**（`data/ui_events.jsonl`）：
  - `omni_start {trigger, return_to, voice_mode, question}` / `omni_ready` / `omni_text` / `omni_interrupted`；
  - `omni_stop {reason, returned_to}`：reason ∈ button / auto_timeout / mode_tab / audit_tab / error / stopped；
  - `omni_auto_return {returned_to, idle_s}` / `voice_mode_return {returned_to, mode, reason}`；
  - `first_use_guide_shown {modes}` / `first_use_guide_dismissed {source}`；
  - 兼容旧事件名 `voice_ai_request`、`omni_fallback_handoff`、`omni_handoff_suppressed`、`page_view(source=voice_mode_tab)`。

## 3. 首次使用引导

- 设备首次启动（数据目录没有 `first_use_seen.json`）且实时问答可用时，弹一次三模式引导卡：
  - 巡检模式：自动盯灶台：有危险会喊你、发提醒；
  - 烹饪模式：放食材 / 手机补图 / 随口说 → 推荐菜、分步教做；
  - 语音模式：带上下文的 AI 自由问答：随便问，结合当前巡检/做菜上下文。
- 点屏幕任意位置关闭（不会穿透点击底层按钮），20 秒超时自动关闭；标记原子写入 `data/first_use_seen.json`，之后不再弹。
- 升级后的旧设备也会看到一次（之前没有该 marker）；`KITCHEN_FIRST_USE=1` 可强制重看。
- 顶栏「语音」是常驻入口，即使关闭引导也随时可达。

## 4. 板端接线

`scripts/board_run.py` 调用 `run_ui_loop(...)` 时传：

- `voice_mode_button=True`：顶栏「语音」直达语音模式（无 `omni_available` 时退回旧语音抓帧行为）；
- `omni_auto_return_sec=float(os.environ.get("KITCHEN_OMNI_AUTO_RETURN_SEC", "25") or 0)`；
- `first_use_guide=True`。

`--no-omni` / `KITCHEN_NO_OMNI=1` 仍会关闭整个语音模式入口（巡检/本地语音不受影响）。

## 5. 验证

- 单测：`tests/test_three_modes.py`（直进语音模式、返回进入前模式、自动返回、顶栏直切、首用引导只弹一次且不穿透点击、上下文与记忆）；
- 相关回归：`tests/test_omni_realtime.py`、`tests/test_ui_voice_omni_angles.py`、`tests/test_recipe_voice_sota_p0_p1.py`、`tests/test_omni_initial_question_round11.py`、`tests/test_xiaoling_omni_wake.py`、`tests/test_board_ui.py`、`tests/test_brand.py`、`tests/test_unified_console_cro.py`；
- 真板核验：部署后检查前屏截图/快照中的三模式顶栏与语音模式右栏、`ui_events.jsonl` 的 `omni_start(return_to)` / `voice_mode_return` / `first_use_guide_shown`，以及管理台页头三模式文案。

## 6. 边界（不夸大）

- 语音模式依赖 MAP MiniCPM-o 5.5 Realtime（qa/prod）或 dev 本机 MiniCPM-o 4.5；失败时留在灶灵 UI 提示「实时问答失败」并自动回原模式，不切换预装应用。
- 语音打断口径：**近端输入路径支持随时打断；内置麦声学路径复测中**。路线 1 已实现固定 160ms AEC、参考能量归一化 VAD、300–500ms 持续语音、1.5–2s 假打断恢复；真板内置麦连续 3 轮声学打断、纯回声 12–30s 零误触与咳嗽/噪声不误触通过后再升级为无条件可打断。
- 语音模式期间后台巡检继续（复用实时台面帧），但 Omni 活跃时语音告警暂存、结束后补播。
