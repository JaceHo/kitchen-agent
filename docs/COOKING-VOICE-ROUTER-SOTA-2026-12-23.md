# 做菜语音问答 SOTA 升级：上下文路由 + 可检索常识库 + 日志回放评测（2026-12-23）

## 背景

真机样本里，冬瓜排骨汤第 1 步「排骨焯水」时用户问「这个水用什么水？」，
SenseVoice 截短成「呃，排骨焯水用什。」「排骨焯水的水。」。旧链路：

- `recipe_qa.is_open_question()` 依赖完整疑问词枚举，截短句漏判；
- `CookSession.handle` 的 L1.5 只有 3 条硬编码水温规则；
- L1/L2/L1.5 都没命中时回到通用修复模板，反问「你是问这一步多久，还是下一步」。

本轮把它补成可解释、可回放的工程闭环，而不是继续堆正则枚举。

## 分层（保持确定性优先，Omni 最后）

| 层 | 模块 | 作用 |
|---|---|---|
| L1 命令/计时 | `kitchen/cooking.py::parse_command` / `CookSession` | 下一步、重复、计时、换步等；命中即执行 |
| L2 菜谱真值 | `kitchen/recipe_qa.py` + `kitchen/cooking.py::_lookup_recipe_question` | 只答菜谱里写明的内容（步骤/用量/时长/原因） |
| L1.5 厨房常识 | `kitchen/culinary_tips.py` + `kitchen/culinary_tips.json` | 动态水温规则 + 31 条可检索常识库（火候/煎鱼/腌肉/豆角安全/米饭水比…） |
| 上下文路由 | `kitchen/context_router.py` | 只在 L1/L2/L1.5 未命中时打分：步骤词重叠 + 截断尾 + 疑问语气 + ASR 置信度/代理 |
| L3 Omni | `kitchen/board_ui.py` | 烹饪对话窗/手动语音，或烹饪模式下带当前步骤/菜名锚定的问句时自动升级；无锚定环境噪声永不升级 |

### 1. 上下文路由（替代 `is_open_question` 作为烹饪态自动升级条件）

`kitchen/context_router.py::decide(text, step=..., dish=..., confidence=..., in_dialog_window=..., manual=..., cooking_mode=...)`
返回 `escalate / score / reasons / signals`，核心信号：

- `step_overlap`：当前步骤/菜名的 2-gram、动作字（水/火/油/盐…）与问句重叠（+0.25）
- `question_tone`：疑问词、疑问语气词、问号、省略式「的水」（+0.35）
- `truncated_tail`：以「用什/用啥/放什/的水/怎/什…」结尾的 ASR 截断尾（+0.20）
- `asr_confidence`：若上游透传 `confidence`（0-1 或 0-100）直接用；没有时用文本质量代理（长度/非中文/口头噪声/重复字），并如实标记 `asr_conf_source="proxy"`
- `noise_like`：英文/韩文/数字/单字/虚词碎片直接压分，强制不升级
- 阈值默认 0.55；`manual` 或 `in_dialog_window`（烹饪对话接力窗/唤醒）允许 `escalate=True`；另外 `cooking_mode=True` 时，30s 接力窗过期后只要问句同时满足「有当前步骤/菜名锚定（`step_overlap` 或 `dish_mention`）+ 问句语气/截断尾 + 非噪声 + 分数过阈值」，也允许 `anchored_escalate` 升级 Omni（真机事故：琥珀核桃仁第1步「微波炉高火烘30秒…」，用户 35s 后问「微波炉不是封闭的吗？」因窗口过期被整段静默）。无锚定闲聊仍不升级。

`kitchen/board_ui.py::_handle_recipe_voice` 集成：

- 仍先跑 `ui.cook.handle(...)`，L1/L2/L1.5 命中就直接答，不会因为路由高分而跳过确定性答案；
- 只有 `res.get("ignored")` 且 `_auto_ai`（`is_open_question` 或路由 `escalate`，有 Omni，非环境噪声）才 `_start_omni_session("voice_auto", text)`；
- 事件日志新增 `route_score / route_escalate / route_reasons / asr_confidence / asr_conf_source`；
- `_drain_voice_queue` / `_handle_manual_text` 支持语音队列 dict `{text, confidence}`（兼容原字符串），为未来 SenseVoice 返回真实置信度留接口。

> 诚实边界：板端 SenseVoice `/asr` 当前只返回文本，没有逐句置信度；当前 `asr_confidence` 是文本质量代理（`asr_conf_source=proxy`），不是伪造的模型置信度。

### 2. L1.5 可检索知识库

- `kitchen/culinary_tips.json`：31 条低风险厨房常识，每条含 `id / triggers(正则) / step_terms / answer`；
- `kitchen/culinary_tips.py`：`lru_cache` 加载并预编译正则，按触发命中数 + 当前步骤词/问句/菜名匹配打分取最高；
- 动态强上下文规则仍保留并优先：排骨/肉类焯水用冷水、蔬菜焯水水开、炖汤一次加够热水、蒸蛋温水；
- 覆盖：焯水放什么/撇浮沫、炒青菜大火、热锅凉油、炒糖色、勾芡、蒸蛋/蒸鱼、煮饺子/煮面、煎鱼/煎豆腐、腌肉/鸡胸、去腥、木耳泡发安全、豆角炒熟、米饭水比、煮粥、土豆丝、冬瓜后放、油温、葱姜蒜顺序、炒蛋、蒜焦、解冻、放盐时机。

### 3. 日志回放评测

`scripts/eval_voice_router.py` 读取板端 `ui_events.jsonl` 快照，重建菜名/步骤后回放
`CookSession.handle(allow_unknown_repair=False, suppress_ai_deferral=True) + context_router.decide(...)`，
统计：

- **答对率**：应直接回答样本中，L1/L2/L1.5 直接答上的比例
- **误升级率**：确定性层已沉默的噪声/碎片样本中，被路由升级 Omni 的比例
- **修复率**：确定性层未答上的问句样本中，路由升级 Omni 救回（而非落回「没听懂」）的比例
- **时延**：单样本本地 `handle + decide` 耗时（不含 Omni 网络/模型）

本次快照（58 条去重样本，42 条按文本去重）结果见 `docs/VOICE-ROUTER-EVAL-2026-12-23.md` 与
`docs/VOICE-ROUTER-EVAL-2026-12-23.json`：

- 答对率 100.0%（4/4）；误升级率 0.0%（0/47）；修复率 100.0%（2/2）；开放问句升级召回 100.0%（2/2）
- 本地路由时延 mean 约 0.07 ms / p95 约 0.07 ms（随机器波动）
- 关键真实样本：`呃，排骨焯水用什。`、`排骨焯水的水。`、`这个水用什么水？` 均由 L1.5 直接答「冷水下锅」；
  `语音是干什？`、`你这个能定时吗？` 由上下文路由升级 Omni；`I.`/`그.`/`嗯。`/`本案些。` 等噪声不升级。

样本量边界：真实日志可直接标注样本仍少（直接可答 4、开放问句 2），指标只代表这批快照；
后续应持续从板端 `ui_events.jsonl` 积累并扩充标注回放，接入真实 ASR 置信度后再更新口径。

## 回归测试

```bash
python3 -m pytest tests/test_context_router_and_kb.py tests/test_culinary_step_tips.py \
  tests/test_recipe_voice_sota_p0_p1.py tests/test_voice_flow.py \
  tests/test_ui_voice_omni_angles.py -q
```

本次本地结果：`64 passed`；新增 `tests/test_context_router_and_kb.py` 覆盖截短问句升级、
噪声不升级、置信度透传、知识库检索与回放脚本。

## 改动文件

- `kitchen/context_router.py`（新增）
- `kitchen/culinary_tips.json`（新增，31 条）
- `kitchen/culinary_tips.py`（动态规则 + 知识库检索）
- `kitchen/board_ui.py`（上下文路由接入、confidence 透传、事件字段）
- `scripts/eval_voice_router.py`（新增）
- `tests/test_context_router_and_kb.py`（新增）
- `docs/VOICE-ROUTER-EVAL-2026-12-23.md` / `.json`（回放评测产物）
- `docs/COOKING-VOICE-ROUTER-SOTA-2026-12-23.md`（本文）