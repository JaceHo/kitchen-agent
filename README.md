# 松果管家 HomeSentry Patrol（松果CAM × MiniCPM 火种计划 S2）

> 赛事：MiniCPM 火种计划 S2 · 智能硬件赛道（2026.12.11–2027.01.15）
> 状态（2026-12-16）：**开发板申请已提交**（北京市昌平区北七家镇未来砚园 14-3-301 / 13120411302）。
> 方向已升级 v2：从「被动监控」改为 **「每天主动向全家汇报的巡检管家」**。

## 一句话

出门前 / 睡前，你对它说一声，它把家里五个点位挨个看一遍，**用语音向全家汇报结果**；发现异常按置信度分级处置——不靠人盯，也不狂轰误报。

## 闭环

```
触发（语音「我出门了」/ 定时 22:30 / 按钮）
→ 逐点位巡检：摄像头帧 → MiniCPM-V 判断（带置信度）
→ 汇总「今日巡检报告」（MiniCPM 文本总结）
→ MiniCPM-o 主动语音播报 + 屏幕报告卡
→ 异常分级处置：高=语音喊话+推送+联动灯/插座 | 中=屏幕+人工确认 | 低=仅日志
→ 事件 JSONL（画面+判断+处置）可回放可复现
```

差异化记忆点：**它每天主动汇报**（proactive agent，踩中 MiniCPM-o 主动交互卖点）+ 多模态双模型分工 + 人在环路的置信度分级 + 全开源。

## 目录

| 路径 | 作用 |
|---|---|
| `sentinel/vision.py` | 单点感知：帧 → MiniCPM-V → 结构化隐患 JSON（本地实测通过） |
| `sentinel/patrol.py` | 巡检编排：多点位轮询 → 汇总报告 → 触发分级处置 |
| `sentinel/events.py` | 事件模型 + JSONL 落盘 |
| `sentinel/actions.py` | 分级处置骨架 |
| `docs/PITCH.md` | 申报/投稿口径文案（最终版） |
| `docs/MOUNTING.md` | 支架与点位安装（含 STEP 孔位解析） |
| `docs/DEMO-SCRIPT.md` | 14 天作战图 + 新分镜 |
| `docs/SUBMISSION.md` | 投稿材料与初审三条对照 |

## 本地快速开始

```bash
cd ~/code/home-sentry && python3 tests/smoke_local.py ~/cowork/scratch/pinecam-spark/prototype/scene.jpg
```

板上运行：`vision.py` 输入换成 CPM Harness 摄像头工具，`patrol.py` 挂到 Skill/定时器。
