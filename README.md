# 松果厨房 Agent · HomeSentry（松果CAM × MiniCPM 火种计划 S2）

> 赛事：MiniCPM 火种计划 S2 · 智能硬件赛道（2026.12.11–2027.01.15）
> 状态（2026-12-18）：**开发板申请已提交**（北京昌平北七家未来砚园 14-3-301）。
> **v3.0「一个身体，两种技能」**：一块板同一套骨架，挂两个 Skill。

## 一句话

**技能一「灶台哨兵」**：出门前/睡前说一声，它俯视厨房把「灶台·水槽·离人」看遍，用语音向全家汇报，异常按置信度分级处置——不靠人盯，也不狂轰误报。
**技能二「今晚吃什么」**：灶台边扫一眼台面，认出食材、推荐两菜、语音分步教你做、到点计时提醒。

## 为什么做双技能

官方赛段页明确写：松果CAM 内置 CPM Harness，「**可扩展工具、编写 Skill**」。
一块板演示「一套编排 × 多种技能」，比任何单一应用都更证明这块板的价值——这正是出题人想看的。
两个技能共享 `patrol.py` 的「采集→判定→分级处置」骨架，互相导流传播素材（安全简报 + 出菜画面）。

## 闭环

```
技能一（安全）：触发（语音「我出门了」/定时22:30）→ 同帧三目标判定
  → 时序状态机：灶热×离人×宽限 → 风险三级
  → 高=语音+推送+联动 | 中=屏幕+确认 | 低=仅日志
  → 每日语音简报（主动汇报）→ 事件哈希链 JSONL

技能二（料理）：语音「今晚吃什么」→ 眼睛识别台面食材（≤800px）
  → 低置信项上屏请用户确认 → 本地菜谱库检索推荐 2 道
  → 分步语音 + 屏幕步骤卡 + 计时提醒；可打断（下一步/重复/换菜）
```

## 目录

| 路径 | 作用 |
|---|---|
| `sentinel/vision.py` | 安全感知：帧 → MiniCPM-V → 结构化隐患 JSON |
| `sentinel/cooking.py` | 料理技能：识别 prompt + 检索 + `CookSession` 交互状态机 |
| `sentinel/recipes.json` | 本地菜谱模板库（48 道，确定性检索，不靠模型自由发挥） |
| `sentinel/patrol.py` | 巡检编排（两技能共用骨架）+ 状态机集成 |
| `sentinel/state.py` | 跨帧状态机：离人×灶热的风险演化（对标打烊的代差） |
| `sentinel/events.py` | 事件模型 + SHA-256 哈希链落盘 + 复核 |
| `sentinel/briefing.py` | 每日安全简报聚合与语音脚本 |
| `docs/PITCH.md` | 申报/投稿口径文案 |
| `docs/COOKING-SKILL.md` | 技能二设计与规格 |
| `docs/EVAL.md` | 食材识别真机探针评测（实测数字） |
| `docs/MOUNTING.md` | 支架与安装（STEP 孔位解析） |
| `docs/DEMO-SCRIPT.md` | 14 天作战图 + v3 分镜 |

## 本地快速开始

```bash
cd ~/code/home-sentry
python3 -m pytest tests/test_events.py tests/test_state.py tests/test_cooking.py -q
python3 tests/smoke_local.py                      # 冒烟（需 :8081 本地模型）
python3 tests/eval_ingredients.py                 # 真机识别评测 → docs/EVAL.md
python3 -c "from sentinel.cooking import recommend; print(recommend(['西红柿','鸡蛋']))"
```

板上运行：`vision.py`/`cooking.py` 的 API 指向平台模型或 CPM Harness 工具，sink 换成扬声器/屏幕/IO 调用，接口签名不变。

## 已知限制（诚实清单）

- 识别样本小（3 张公开图），现场准确率待板到复测；
- 菜谱库 48 道上限，极约束场景退化为固定套路兜底；
- 单块板只有厨房一个机位，扩展位（窗/门）需后续板卡；
- 安全线只做辅助留痕，不能替代燃气报警器与法定检查。
