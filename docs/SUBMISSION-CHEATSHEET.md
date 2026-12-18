# 提交速查一页纸（R6 · 申请问卷可直接粘贴）

> 2026-12-18 版；数字均可复算（`pytest -q` = 37 passed；`scripts/coverage_report.py` = 完全匹配覆盖 49/82、高频 20 样全 ≥2 道）。

## 项目名称
**松果厨房助手 KitchenAgent —— 一个身体，多种技能的厨房助手**

## 一句话
别人在检查灶台，我们在替全家盯着灶台、顺手教你做菜：同一块松果CAM，双模式时序状态机做无人值守灶台盯防，确定性检索+语音做「今晚吃什么」料理教学。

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
- **37** tests 全绿（感知/状态机 17 + 料理/会话/容错 18 + 回放器 2）；**82 道真实菜谱**（UGC 结构化+策展，非模型随机生成），完全匹配覆盖 49/82、高频 20 样全 ≥2 道；
- **4–12s/帧** 真机单帧推理（≤800px），据此否决连续盘点与生成式菜谱（实测证据 `EVAL.md`）。

## 撞车结论（2026-12-18 终扫）
「厨房/灶台监控」在 B站/小红书/GitHub/公开网页 **0 命中**；Discord `#showcase` 为盲区待人工复核（`COLLISION-SCAN-2026-12-18.md`）。与最强竞品差异见 `COMPETITION.md`。

## 隐私口径（精确版）
本地状态机闭环；仅推理帧走官方 MAP API（不留存转发，条款以官方为准）；出网仅事件哈希；**非连续录像、只在判定时刻抓单帧**。
