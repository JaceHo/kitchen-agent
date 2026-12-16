# 松果管家 HomeSentry Patrol（松果CAM × MiniCPM 火种计划 S2）

> 赛事：MiniCPM 火种计划 S2 · 智能硬件赛道（2026.12.11–2027.01.15）
> 状态（2026-12-16）：**开发板申请已提交**（北京市昌平区北七家镇未来砚园 14-3-301 / 13120411302）。
> v2.1 定稿：**一块板、一个厨房机位、同视场多目标**，主动向全家语音汇报。不做人工搬运走点。

## 一句话

出门前 / 睡前说一声，它俯视厨房把「灶台·水槽·离人」一次看遍，**用语音向全家汇报**；异常按置信度分级处置——不靠人盯，也不狂轰误报。

## 闭环

```
触发（语音「我出门了」/ 定时 22:30 / 按钮）
→ 同一帧多目标判定：灶台(明火/余温/干烧) · 水槽(未关紧/积水) · 离人
→ 汇总一句话报告（MiniCPM 文本总结）
→ MiniCPM-o 主动语音播报 + 屏幕报告卡
→ 异常分级处置：高=语音喊话+推送+联动灯/插座 | 中=屏幕+人工确认 | 低=仅日志
→ 事件 JSONL（画面+判断+处置）可回放可复现
```

扩展位（窗户/插排/门）需第二、三块板接入，接口已在 `patrol.py` 预留，不是本作品演示范围。

## 目录

| 路径 | 作用 |
|---|---|
| `sentinel/vision.py` | 单点感知：帧 → MiniCPM-V → 结构化隐患 JSON（本地实测通过） |
| `sentinel/patrol.py` | 巡检编排：单视场多目标 → 汇总报告 → 分级处置；扩展点位接口 |
| `sentinel/events.py` | 事件模型 + JSONL 落盘 |
| `sentinel/actions.py` | 分级处置骨架 |
| `docs/PITCH.md` | 申报/投稿口径文案（最终版） |
| `docs/MOUNTING.md` | 支架与安装（含 STEP 孔位解析） |
| `docs/DEMO-SCRIPT.md` | 14 天作战图 + 分镜 |
| `docs/SUBMISSION.md` | 投稿材料与初审三条对照 |

## 本地快速开始

```bash
cd ~/code/home-sentry && python3 tests/smoke_local.py ~/cowork/scratch/pinecam-spark/prototype/scene.jpg
```

板上运行：`vision.py` 输入换成 CPM Harness 摄像头工具，`patrol.py` 挂到 Skill/定时器。
