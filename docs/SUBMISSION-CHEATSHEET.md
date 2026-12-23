# 提交速查一页纸（R8 · 申请问卷可直接粘贴）

> 2026-12-23 版（品牌更新为 灶灵 ZaoLing）；硬数字统一见 `docs/METRICS.md`（由 `scripts/metrics_report.py` 现场复算生成），`scripts/coverage_report.py` 可复算菜谱覆盖。

## 项目名称
**灶灵 ZaoLing —— 一块板，两个专家：离开厨房替你盯灶台，回到厨房教你开小灶**

## 一句话
别人在检查灶台，我们在替全家盯着灶台、顺手教你做菜：同一块松果CAM，双模式时序状态机做无人值守灶台盯防，确定性检索+语音做「灶台私厨」料理教学。

## 官方四方向命中
① 智能家居/家庭中枢 = 技能一正命中 · ③ 教学/学习助手 = 技能二骨架同构（识别→分步→问答）· ②④ 预留扩展位/诚实未覆盖（`PITCH.md` §4）。

## 红线回答：模型输出驱动后续动作（动作 ← 判定对照样例）
回放器实测（`python -m kitchen.replay <events.jsonl>`；示例为单测夹具、字段与真机一致）：

```
[a928cd7071ad] vision kitchen 明火离人     score=0.90→high 计划['screen_alert','voice_callout','push']           实际[同上]
[4393e6e682b5] voice  kitchen 水龙头未关   score=0.60→mid  计划['screen_alert','manual_confirm']               实际[同上]
```

每条 Event 落盘含 `source|verdict|confidence|score|actions|evidence|SHA-256链`（`kitchen/events.py`），无人工环节。

## 三个硬数字
- 全量测试收集/通过数以 `docs/METRICS.md`（`pytest --collect-only -q` 现场解析）为准；**163 道真实菜谱**（UGC 结构化+策展，非模型随机生成），常见食材池 82/82 覆盖（ratio 1.0）、高频 20 样全 ≥2 道（`scripts/coverage_report.py`）；带计时菜谱 17 道、0 越界；
- **本机 VLM 延迟**：4.7-1B 冷启首图 3.47s，热态夹具 0.44–0.62s（2026-12-23 冒烟）；4.6 历史基线 4–12s/帧；板上 MAP 实测 p50 1.29s / max 1.62s（3/3）；局域网本地 MiniCPM-V 4.6 历史单样本 8.48s；据此否决连续盘点与生成式菜谱（实测证据 `EVAL.md`）。

## 撞车结论（2026-12-18 终扫）
「厨房/灶台监控」在 B站/小红书/GitHub/公开网页 **0 命中**；Discord `#showcase` 为盲区待人工复核（`COLLISION-SCAN-2026-12-18.md`）。与最强竞品差异见 `COMPETITION.md`。

## 提交前最终闸门（2026-12-20 新增）
```bash
python3 scripts/claims_lint.py                     # 隐私/效果口径 + 菜谱数字一致（0 违规才过）
python3 scripts/review_packet.py --live --strict   # 硬闸 + PENDING 清零（板证据/板数字/视频/EVAL 未测项）
```

产物 `docs/REVIEW-PACKET.md` 把初审 F1–F6 与终评 W1–W6 逐条对到可复算证据（黄金路径实跑、哈希链、测试收集数、菜谱覆盖、口径扫描）。`--strict` 只在板到、EVAL 回填、视频就位后通过；在此之前带着 PENDING 如实提交，不删项不造数。

## 隐私口径（精确版）
本地状态机闭环；视觉语义理解仅推理帧走官方 MAP API（不留存转发，条款以官方为准）；出网仅限：① 推理帧 ② 结构化事件（类型/时间/SHA-256 哈希）；**非连续录像、只在判定时刻抓单帧**。

## GitHub 状态与核验（已于 2026-12-23 设为 public）
- 公开仓库：`JaceHo/kitchen-agent`（仓库名沿用旧名；默认分支 `main`；MIT 许可 `LICENSE`）；
- 公开后用无 Cookie 请求核验：
```bash
curl -sI https://github.com/JaceHo/kitchen-agent | head -1
curl -sI https://raw.githubusercontent.com/JaceHo/kitchen-agent/main/README.md | head -1
```
- 若需回退私有（仅在误公开/安全事件时）：
```bash
gh repo edit JaceHo/kitchen-agent --visibility private --accept-visibility-change-consequences
```
