# 投稿材料与初审对照

## 入口与截止

- 作品提交问卷（飞书）：https://modelbest.feishu.cn/share/base/form/shrcnmHMTNWMrPKwNVX6mgv4F2b
- 截止 **2027.1.15**；截稿后仍可初审留板，不含奖项。初审 **2 个工作日**反馈。

## 材料清单

| 材料 | 要求 | 现状 |
|---|---|---|
| 演示视频 | ≤3min，真实场景完整闭环 | 分镜见 `DEMO-SCRIPT.md`（170s 版）；当前有 `video/zaoling_demo_animatic_draft.mp4` 分镜草稿，**真板实拍成片待补/剪辑** |
| 项目说明 | 场景/用户/问题/闭环/创新点 | `PROJECT.md` |
| 开源仓库 | 提示词+Skill+配置+日志样本 | **已公开**：<https://github.com/JaceHo/kitchen-agent>（main；MIT） |
| 事件日志 | 画面+判断+处置三件套 | `kitchen/events.py` 自动落盘（SHA-256 哈希链） |
| 真机评测 | 识别链路实测数字 | `docs/EVAL.md`（3 图小样本 + 已知限制） |

## 初审三条 → 我们的证据映射（v3.0 双技能）

1. **硬件参与·模型贡献明确** → 松果CAM 厨房机位；每次动作对应一条 V/o 判定记录（安全哨兵 + 料理技能，非预装应用）。
2. **场景具体·结果可验证** → 自有新房真实事件；视频逐条对得上 `events.jsonl` 哈希链。
3. **过程可查·材料可复现** → 仓库含提示词/两个 Skill/菜谱库/配置；感知与料理链路本地可复跑（`tests/`，含真机评测夹具）。

## 提交后动作

- 回执截图存 `~/cowork/scratch/pinecam-spark/`；
- 看板卡 `t_bc46ac5e` 更新为 submitted（附回执）；
- 通知老板：2 个工作日内反馈初审；若过初审 → 申请留板，同步案例传播。
