# HomeSentry · 居家安全哨兵（松果CAM × MiniCPM 火种计划 S2）

> 赛事：MiniCPM 火种计划 S2 · 智能硬件赛道（2026.12.11–2027.01.15）
> 状态（2026-12-16）：**开发板申请表已提交**（收件：北京市昌平区北七家镇未来砚园 14-3-301 / 13120411302），等滚动审核寄板。
> 一句话：把「摄像头只录像、不判断、不行动」变成「看到→判断→分级处置」的居家闭环。

## 闭环

```
采集(摄像头帧) → MiniCPM-V 判断(隐患+置信度) → MiniCPM-o 语音提醒/答疑
→ Agent Harness 分级处置(屏幕告警 | VoxCPM 喊话 | 联动灯/插座 | 微信推送)
→ 事件日志(画面+判断+处置) 可回放可复现
```

## 目录

| 路径 | 作用 |
|---|---|
| `sentinel/vision.py` | 感知模块：图/帧 → 本地 MiniCPM-V（llama.cpp）→ 结构化隐患 JSON |
| `sentinel/events.py` | 事件模型 + JSONL 落盘（过程可查） |
| `sentinel/actions.py` | 分级处置骨架（高=立即语音+推送；中=屏幕+人工确认；低=仅日志） |
| `docs/PROJECT.md` | 方案与评审口径对齐 |
| `docs/MOUNTING.md` | 支架与三个点位安装方案（含 STEP 孔位解析） |
| `docs/DEMO-SCRIPT.md` | 14 天借用期作战图 + 演示视频分镜 |
| `docs/SUBMISSION.md` | 投稿材料与初审三条对照 |
| `tests/smoke_local.py` | 本地冒烟：真实图片 → 结构化输出 |

## 本地快速开始（无需开发板）

```bash
cd ~/code/home-sentry
python3 -m venv .venv && source .venv/bin/activate   # 仅需标准库，venv 可选
python3 tests/smoke_local.py ~/cowork/scratch/pinecam-spark/prototype/scene.jpg
```

板上运行：把 `vision.py` 的图片输入换成 CPM Harness 的摄像头工具帧，其余不动。

## 时间线（硬约束）

- 申请滚动审核，最后寄出 **2027.1.8**
- 借用期 = **签收次日起 14 个自然日**（晚到设备仍享完整借期）
- 投稿截止 **2027.1.15**（截稿后可初审留板，不含奖项）
