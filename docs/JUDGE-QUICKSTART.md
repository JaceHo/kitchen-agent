# 评委复现一页纸（JUDGE QUICKSTART）

> 一条主线：**同一块松果CAM = 灶台哨兵 + 今晚吃什么**；机制 = 双模式时序状态机 + 决策时序（先盘点后推荐）
> + 多模态证据链 + 本地 MiniCPM/预筛降本。所有数字可现场复跑，未测项在 `docs/EVAL.md` 明示。

## 1. 硬件/模型分工（先看这一张）

- 板端本地：相机/640×480 触屏/麦/扬声器、SenseVoice ASR、YOLO11 Pose 人在场旁证、状态机、帧差预筛、事件哈希链；
- 视觉语义：qa 默认官方 MAP `MiniCPM-V-4.7-1B`；可切换 **LAN 本地 MiniCPM-V 4.6**（`docs/LOCAL-MODEL.md`）；
- 实时问答：MAP `MiniCPM-o 4.5 Realtime`（板端）或本地 `MiniCPM-o 4.5 GGUF`（dev）；
- 断网：unknown 转人工 + 本地提示音/缓存 + 状态机继续计时（不假报 safe）；
- 闲时省电：默认 30s 降亮 / 90s 熄屏，安全巡检与语音唤醒保持；触摸/语音/告警秒级恢复（`docs/POWER-SLEEP.md`）。

## 2. 5 分钟复现（Mac dev，无需板）

```bash
cd ~/code/kitchen-agent
source ~/.config/kitchen-agent/map.env 2>/dev/null || true
python3 scripts/claims_lint.py
python3 scripts/golden_path_demo.py
pytest tests/test_prefilter.py tests/test_omni_realtime.py tests/test_arch_upgrade_2026_12_21.py -q
./misc_service/dev.sh mimic check --services
```

期望：claims_lint PASS；golden path 事件链 `ok=true`、断网 unknown；全 mimic 三服务 PASS。

## 3. 真机 1 分钟验收（板在线时）

```bash
ssh camai 'cd /maixapp/kitchen-agent && md5sum kitchen/board_ui.py kitchen/patrol.py kitchen/prefilter.py'
ssh camai 'cd /maixapp/kitchen-agent && KITCHEN_ENV=qa \
  python3 scripts/board_run.py --env-file /root/.config/kitchen-agent/map.env \
  --rounds 1 --targets stove,person --no-push --json-out /tmp/judge_report.json'
```

或直接看板端 launcher：`kitchen_agent` 触屏 UI（巡检 / 今晚吃什么 / 边做边问）。

## 4. 证据文件索引

| 主张 | 证据文件/命令 |
|---|---|
| 硬件真参与 | `data/board_evidence.json`（hostkind=board）、`data/kitchen_real_map.json`（真实厨房灶台视角）、真机 UI 渲染截图、`scripts/board_preflight.py` |
| 板上 MAP 延迟 | `data/map_latency.json`：3/3，p50 1.29s，max 1.62s |
| 本地 MiniCPM 贡献 | `data/lan_local_vlm_board.json`、`data/board_p0_p1_evidence.json`、`docs/LOCAL-MODEL.md` |
| 预筛降本 | `data/board_prefilter_bench.json`：真实厨房静态 4轮×3 目标 → 12→5（58.3%）；`kitchen_real_prefilter_stove_view.json`：12→3（75.0%） |
| 断网失败路径 | `data/board_offline_failure.json`：真实厨房 URLError → risk=unknown + `screen_alert+manual_confirm` + local_yolo 补字段 + chain ok |
| 闲时省电 | `data/board_power_test.json`：背光 49.47→24.21→0→49.47，触摸/语音唤醒预览恢复 156/267ms，CPU 忙占比 32.94%→20.03%（无功率计，不写瓦数）；`tests/test_power_sleep.py` |
| 饮食记忆/营养粗估 | `docs/NUTRITION-MEMORY.md`、`docs/CRO-AUDIT-2026-12-22-NUTRITION-MEMORY.md`；`pytest tests/test_nutrition_memory.py tests/test_nutrition_ui_integration.py -q`（内核 140 passed/2 skipped + UI 集成 14 passed；粗估±30%，非医疗建议） |
| 全量测试 | `pytest tests/ -q`（当前收集 1595 例；dev 全量 1560 passed / 35 skipped） |
| 口径守卫 | `scripts/claims_lint.py` + `docs/REVIEW-PACKET.md` |
| 演示脚本 | `docs/DEMO-SCRIPT.md`（唯一 3 分钟版；手机远程确认标为规划中） |

## 5. 隐私精确口径（与 `docs/PITCH.md` §0.1 一致）

判定/状态机本地闭环；视觉推理帧按配置走 MAP API 或局域网本地 MiniCPM-V；**非连续录像、只在判定时刻抓单帧**；
出网仅限推理帧 + 结构化事件（类型/时间/SHA-256 哈希）；不存原始视频流。断网仍能本地告警。