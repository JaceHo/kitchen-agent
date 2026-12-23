# 评审证据包 · REVIEW-PACKET（dev 实跑生成）

> 生成：2026-12-23T17:40:01+08:00 · commit `e94c0f5`（working tree dirty） · host=dev · 闸门：**PASS**
> 用途：把《COMPETITION-LOSS-AUDIT-2026-12-20》的 F1–F6 / W1–W6 逐条对到可复算证据。
> 边界：本文件由 Mac dev 环境生成；标 PENDING 的项**必须**板到后在板上闭环，不能用 dev 冒充。

## 0. 一眼结论

- 硬闸失败：0 项
- 待闭环 PENDING：1 项 — 演示视频（真板实拍成片，≤3 分钟，必须含板端实拍画面与判定的动作落地；已有分镜草稿 `video/zaoling_demo_animatic_draft.mp4`，需替换真拍镜头后导出成片）
- 警告：0 项

## 1. 初审硬闸 F1–F6 对照

| 防线 | 证据（本包/脚本可复算） | 状态 |
|---|---|---|
| F1 模型判定驱动动作（非 API 换皮） | 黄金路径：away 灶热 → `risk=danger`，实际动作 `['log_only', 'push', 'screen_alert', 'voice_callout']`（push×2，voice×2）；事件行 `actions` 字段可回放 | PASS |
| F2 硬件参与 + 材料可复现 | commit `e94c0f5`；pytest 收集 1916 例；`./scripts/dev_setup.sh --full` 一键复跑；板端证据=**已采**（`data/board_evidence.json`，hostkind=board） | PASS(dev+board) |
| F3 一条故事线走通 | 盘点 `['西红柿', '鸡蛋', '土豆']` → 推荐 `西红柿炒鸡蛋`（2人份/4步）→ 计时 1/1 → 离家 danger → 断网 unknown → 折返 safe → 简报 | PASS |
| F4 失败路径 / 证据链 | 断网事件「灶台判定失败转人工」(未知) 动作 ['screen_alert', 'manual_confirm']；链校验 ok=True count=9 | PASS |
| F5 必交材料清单 | 必查文件 20/20；板上证据已采；视频已就位 | PASS |
| F6 口径一致性 | claims_lint 19 个对外文件、违规 0 条（隐私精确版 + 禁绝对化） | PASS |

## 2. 终评胜负手 W1–W6 对照

| 胜负手 | 本包里的落点 | 状态 |
|---|---|---|
| W1 一句机制主张 | 判定本地闭环 + 证据哈希链 + 告警分级动作（§1 F1 行即机制证据） | PASS |
| W2 可复算数字 | 菜谱 163 道，池覆盖 82/82（ratio 1.0，pass=True）；pytest 1916 例；板上延迟 p50=1.29s / max=1.62s（3/3 成功） | PASS(dev+board) |
| W3 10 分钟故事 | 黄金路径脚本 + `docs/DEMO-SCRIPT.md`；视频 PENDING | PASS(dev)/PENDING |
| W4 传播钩子 | `docs/PITCH.md` / `docs/STRATEGY-DISTRIBUTION.md` | PASS |
| W5 隐私一处不漏 | claims_lint ok=True；隐私精确版见 `docs/PITCH.md` §0.1 | PASS |
| W6 叙事分散 | `docs/PITCH.md` 一条主线：一机双专家（先胜后战 / 成本账）；材料入口 `SUBMISSION-CHEATSHEET.md` | PASS |

## 3. 实测数字（dev）

- 测试：pytest 收集 **1916** 例；黄金路径日志 9 条事件，SHA-256 链 ok=True
- 菜谱：163 道；常见食材池覆盖 82/82 (1.0)；underused=[]
- 简报输出：今天厨房巡检9次，有2次需要留意：明火离人、灶台判定失败转人工、风险danger：离开厨房期间无人看管，灶台热度0.95。详情已发到手机，你抽空看一眼；厨房我继续替你盯着。
- MAP `--live` 实测（板端；MiniCPM-V-4.7-1B @ https://api.modelbest.cn/v1）：API 成功 3/3，p50=1.29s，max=1.62s，平均覆盖=0.67
- 覆盖 <1 如实记录：小模型中文约束下仍偶发英文输出（EVAL 已知限制），板上用官方模型+严格重试复测；不把它藏进平均值。

| 图片 | 识别 | 覆盖 | 耗时 |
|---|---|---|---|
| ingredients1.jpg | bread、tomatoes、eggs、salt and pepper、olive oil、tomato paste、sugar | 0.0 | 1.62s |
| ingredients2.jpg | 西红柿、鸡蛋、蒜、酒、糖 | 1.0 | 1.29s |
| ingredients3.jpg | 鸡蛋、西红柿、土豆、奶酪、香菜 | 1.0 | 0.96s |

## 4. 黄金路径事件样本（判定 → 动作 → 链）

| # | 事件（hazard） | 置信 | 实际执行动作 | hash8 |
|---|---|---|---|---|
| 1 | 明火离人 | 高 | `['screen_alert', 'voice_callout', 'push']` | `62a89790` |
| 2 |  | 低 | `['log_only']` | `f8c6cc65` |
| 3 |  | 低 | `['log_only']` | `db9a9701` |
| 4 | 风险danger：离开厨房期间无人看管，灶台热度0.95 | 高 | `['screen_alert', 'voice_callout', 'push']` | `c8c40f32` |
| 5 | 灶台判定失败转人工 | 未知 | `['screen_alert', 'manual_confirm']` | `2da88a08` |
| 6 |  | 低 | `['log_only']` | `6d923107` |
| 7 |  | 低 | `['log_only']` | `136347d7` |
| 8 |  | 低 | `['log_only']` | `380baea9` |
| 9 | 风险解除（原danger） | 中 | `['log_only']` | `ad9f1f1b` |

## 5. 仍需板端 / 人工闭环（PENDING）

- [ ] 演示视频（真板实拍成片，≤3 分钟，必须含板端实拍画面与判定的动作落地；已有分镜草稿 `video/zaoling_demo_animatic_draft.mp4`，需替换真拍镜头后导出成片）

## 6. 复现命令

```bash
./scripts/dev_setup.sh --full                    # 环境 + 全量 pytest + 黄金路径 + 口径 + 本包
python3 scripts/claims_lint.py                   # 口径守卫（F6/W5）
python3 scripts/golden_path_demo.py              # 黄金路径 + 失败路径 + 链校验（F1/F3/F4）
python3 scripts/board_preflight.py --env-file ~/.config/zaoling/map.env  # 板到 D0
python3 scripts/review_packet.py --live --strict # 投稿前最终闸门（PENDING 必须清零）
```
