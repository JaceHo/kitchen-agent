# 灶灵 ZaoLing · 松果厨房双技能智能体（松果CAM × MiniCPM 火种计划 S2）

> 对外品牌：**灶灵 ZaoLing** —— 一块板，两个专家：离开厨房替你盯灶台，回到厨房教你开小灶。
> 项目目录与仓库部署路径：`~/code/zaoling` → `/maixapp/zaoling`（板端 launcher app id 保留 `kitchen_agent`、Python 包保留 `kitchen`、环境变量保留 `KITCHEN_*`，兼容已有启动与配置契约）。

> 赛事：MiniCPM 火种计划 S2 · 智能硬件赛道（2026.12.11–2027.01.15）
> 当前状态（2026-12-23）：**松果CAM 实机已部署并真机验收**（`maixcam2-943c`，`qa` profile；launcher / zaoling-console 统一站（8770 管理台 + `/capture` 手机补拍）/ 边端 640×480 触屏 UI / Omni / 语音 / 本地补拍均在线）。
> 本轮真板补测：历史巡检审计 unknown 3.53%（822 轮/45.3h，办公桌场景为主，真实厨房 6 场景动态评测未完成）；看门狗 `kill -9` 自恢复 3.523s；soak 发现管理台看板重哈希全部照片致 OOM 并已修复（看板只验最近 12 条 + 哈希缓存，API 1.37–1.66s）；post-fix 24h soak 进行中未满 24h。详见 `docs/EVAL.md` 与 `docs/SUBMISSION-READINESS-2026-12-23.md`。
> 公开仓库：<https://github.com/JaceHo/zaoling>（默认分支 `main`；MIT 许可见 `LICENSE`；Gitee 为私有开发镜像 <https://gitee.com/kimiscircle/zaoling>）。
>
> **混合模型架构**：板端本地 SenseVoice ASR + YOLO11 Pose 旁证 + 状态机/证据链；视觉语义理解默认走官方 MAP MiniCPM-V（或 **局域网本地 MiniCPM-V 4.7-1B**，见 `docs/LOCAL-MODEL.md`）；实时问答支持 MAP MiniCPM-o Realtime 与 dev 本机 MiniCPM-o 4.5；断网时按 unknown 转人工并用本地屏幕/提示音兜底。

## 一句话

**技能一「灶台哨兵」**：按「离开厨房/在家」双模式盯灶台——灶还热 + 厨房无人看管时，分级喊话、推送、联动；每天固定时刻用语音向全家汇报。
**技能二「灶台私厨」**：一日三餐都能用——灶台边扫一眼台面，认出食材、推荐两菜、语音分步教你做、到点计时提醒。（口语说「今天吃什么」「吃什么」都能进；旧口语口令继续兼容）

> 模式命名：正式对外为 **巡检模式（灶台哨兵）/ 烹饪模式（灶台私厨）**；「菜谱」仅指菜谱库/菜谱详情，旧口令「菜谱 / 菜谱模式」保留为语音输入别名。

## 关键设计：为什么拆「离开厨房」和「离画框」

早期版本把「人不在厨房画面」直接当风险信号，这是错的——人可能只是去拿调料。对标市面产品 Stovyn 的独立场景「You left with the stove on」，本作品把语义拆开：

| 信号 | 来源 | 含义 |
|---|---|---|
| `person_present` | 摄像头画面（+ 板端 YOLO11 Pose 旁证） | 人在不在灶台边（可见性） |
| `mode` | 语音「我出门了」/门磁/地理围栏 | 厨房有人值守 home / 离开厨房无人值守 away |

- **人在灶台边 = safe（最高优先级）**：视觉是实时信号、模式是陈旧标签；
- **away + 灶热 + 无人** = warn（留 30s 折返宽限），超窗升 danger；
- **home + 灶热 + 无人** = warn，超 60s 未归升 danger；
- **任何模式 + 「我在这里」** = 确认窗口内降级 safe（人在环路，对齐 Stovyn 的 "I'm here"）；
- **unknown 不假报 safe**：VLM 失败/解析不了 → 判「判定失败转人工」，不编造正常/危险；
- **切页不脱岗**：烹饪页、复盘页与 Omni 实时问答期间后台巡检继续运行（复用主线程实时台面帧，不二次开相机）；安全告警以全局告警条显示，Omni 活跃时语音告警暂存并在结束后补播。

数据锚点：NFPA 2017–2021 年均，烹饪火灾占住宅火灾 **49%**、死亡 **18%**，其中约 **48%** 与无人看管相关。

## 升级链

判定 → 响应窗口（屏幕+「我在这里」语音确认）→ 本地语音喊话 → 手机推送（**飞书机器人私聊（默认）** / Server酱 / WxPusher，当前单向；管理台「通知与硬件」可发测试消息）→（可扩展）紧急联系人/继电器。每级都需人工响应才闭环；对应 `actions.py` 的 high/mid/low 分级。

## 闭环

```
技能一（安全）：触发（语音「我出门了」/定时22:30）→ 同帧三目标判定
  → 双模式时序状态机：灶热×在场×mode → safe/warn/danger
  → 高=语音+推送+联动灯/插座 | 中=屏幕+确认 | 低=仅日志
  → 每日语音简报（主动汇报）→ 事件 SHA-256 哈希链 JSONL

技能二（料理）：「灶台私厨」/ 说「今天吃什么」→ ①拍一下：固定机位台面帧 + 手机/板载补拍
  冰箱内腔（inventory_from_photos 多帧合并，≤800px）
  → ②语音兜底（罕见食材）→ 本地菜谱库检索推荐 2 道（推荐先于拿菜，非马后炮）
  → 按推荐备菜 → 分步语音 + 屏幕步骤卡 + 计时；可打断（下一步/重复/换菜/边做边问）
```

## 闲时省电：安全不沉睡，操作秒唤醒

板端默认 **30s 降亮（背光 25）/ 90s 熄屏（背光 0 + 停整屏重绘 + 相机预览降到 ~1fps + 关辅助灯）**；
前提是最近巡检 `risk=safe` 且无未确认告警，任何 `unknown/warn/danger`、做菜计时、Omni、语音/TTS、相机识别中都保持唤醒。
触摸、语音口令、巡检告警/失败、计时到点都会立即恢复背光并重绘（默认保留本地 SenseVoice 监听；可选 `--idle-sleep-audio` 更深省电）。

真机实测（`data/board_power_test.json`，`scripts/board_power_bench.py`）：背光 `49.47 → 24.21 → 0 → 49.47` 硬件回读；触摸/语音唤醒后预览帧恢复 **156ms / 267ms**；预览约 `4.66fps → 1.06fps`；脚本负载下 CPU 忙占比均值 `32.94% → 20.03%`。**无功率计，不写瓦数**；设计与诚实边界见 `docs/POWER-SLEEP.md`。

## 家庭饮食记忆与营养粗估（第四类持久记忆，dev 已验证）

在忌口偏好（`PreferenceMemory` + `resume.json`）与做菜进度（`CookSession` 续做）之后，补上**长期饮食历史 + 家庭营养参考**：做菜完成或用户明确说「开饭 / 记一下这顿」才记账 → 对照《中国居民膳食指南（2022）》食物组与《中国居民膳食营养素参考摄入量（2023 版）》关键营养素 → 按缺口推荐下一顿（遵守忌口/避开最近吃过/优先现有食材）。支持「今天营养怎么样 / 今天吃了什么 / 还能吃什么 / 改成1人份 / 删除上一顿 / 清空饮食记录 / 营养档案 / 加一个老人」。

**边界**：菜谱无克重，按 2 人份 + 食材类别默认克重**粗估 ±30%**，非医疗建议；不做医疗诊断、处方、精确热量承诺、云端健康档案。存储 `diet_log.jsonl`（0600、SHA-256 哈希链、30 天滚动、不存照片/音频）+ `diet_profile.json`，坏链拒读且只允许显式清空恢复。细节与 CRO 审计见 `docs/NUTRITION-MEMORY.md`、`docs/CRO-AUDIT-2026-12-22-NUTRITION-MEMORY.md`。

## Agent Harness：统一上下文 / 经验记忆 / 按需视觉验证（dev 已验证）

在既有确定性模块外补了一层薄 `KitchenAgentHarness`：`SessionContext` 汇总页面/模式/风险/当前菜与步骤/食材池/家庭档案/今日粗估/偏好/经验摘要，动作注册表统一 `start_cook`、`cook_next`、`log_meal`、`gap_recommend`、`acknowledge_alert`、`verify_visual`、`remember_experience`，每轮走 `observe → decide → act → verify → remember`，不推翻原有状态机与菜谱逻辑。四类记忆各司其职：factual（忌口/家庭档案）、working（SessionContext/CookSession）、episodic（`diet_log.jsonl` + append-only `experience_log.jsonl`，SHA-256 哈希链/0600/可删可清）、procedural（`recipes.json`）。

按需视觉验证只在步骤切换、用户说完成、巡检风险变化时触发，后台单飞线程调用本地 VLM（默认异步不阻塞 640×480 UI，步骤验证默认 45s 节流；`KITCHEN_VISUAL_VERIFY=0` 可关），结果写 `visual_verify` 事件与审计链；缺帧/模型失败诚实返回 skipped/error，不伪造确认。

长期记忆不引向量库/通用图库：常做菜按 14 天半衰期加权（偏好变化 90 天窗口 + 30 天半衰期），只截断派生视图、不改 append-only 哈希链；从 `audit.jsonl` + `ui_events.jsonl` 派生紧凑 **Action Memory**（常用份数、步骤推进按钮/语音、换菜/改份数频次、语音成功/失败计数，只存聚合计数不存原文/音频）；`available_actions(context)` 按页面/模式暴露可行动作（烹饪页/巡逻页/做菜中不同），`harness_cycle` 记录动作视图。P1 补了普通 dict 关系索引（`kitchen/relation_index.py`）：推荐态语音「换一道类似的」按食材/标签重叠替换当前位（最多 5 轮、做菜中不静默换、写审计链），「没有西红柿怎么办」只做同食材组共现替代提示（不改池不改步骤、明确不是营养等价）。细节与 dev 验证（硬数字统一见 `docs/METRICS.md`，由 `scripts/metrics_report.py` 可复算）见 `docs/HARNESS-MEMORY.md`。

## 模型分工（dev / qa / prod）

| 能力 | dev（Mac 本机） | qa（松果CAM 实机） | prod（评审冻结） |
|---|---|---|---|
| 视觉 VLM | 本地 llama.cpp :8081 `MiniCPM-V-4_7-1B-Q4_K_M` | 官方 MAP `MiniCPM-V-4.7-1B`；可显式覆写为 **LAN 本地 MiniCPM-V 4.7-1B** | MAP API，缺 `MAP_API_BASE`/`MAP_MODEL` 拒绝启动 |
| 语音输入 | 本地 SenseVoiceSmall ONNX | 板端本地 `maix.sensevoice` | 同 qa |
| 语音播报 | 本地 VoxCPM2 :8095 | MAP VoxCPM2 + TTS 持久缓存/本地提示音兜底 | 同 qa |
| 实时问答 Omni | 本地 MiniCPM-o 4.5 GGUF (`llama.cpp-omni` /backend)，可跑全 mimic | MAP MiniCPM-o 5.5 Realtime（qa/prod）；失败留灶灵 UI，不切换预装应用 | 同 qa |
| 语音问答与打断 | 顺序多轮已真板实测；本地近端 VAD + `force_listen` 停播重放已接入；QA USB 输入路径 3 轮通过 | 同左；**真机内置麦声学打断（外放回声/声压）待复测**（`docs/EVAL.md`） | 同 qa |
| 本地 CV 旁证 | 夹具/可模拟 | 板端 `yolo11s_pose.mud` 仅报人在场旁证，失败回退云 VLM | 同 qa |
| 降本预筛 | 16×16 帧差 `PrefilterState`（默认 `max_reuse_sec=60`，到期强制重判） | 同左（静止帧跳过 VLM 调用，复用旧判定，状态机继续按时间推进） | 同 qa |

## 目录

| 路径 | 作用 |
|---|---|
| `kitchen/vision.py` | 安全感知：帧 → MiniCPM-V → 结构化隐患/器具状态 JSON（有界重试/unknown 降级） |
| `kitchen/perception.py` | 多模态融合：视觉 appliance 事件 + 音频旁证接口 → 灶热证据（板端音频分类器尚未接入生产巡检，roadmap；无证据报 unknown） |
| `kitchen/patrol.py` | 巡检编排 + 状态机集成 + 同帧/跨轮帧差预筛复用 + 本地 YOLO 旁证 |
| `kitchen/prefilter.py` | 16×16 灰度帧差预筛（默认 `max_reuse_sec=60` 到期强制重判；生产同画面 unknown 冷却 120s 再探测）+ 可复算 `call_budget` 成本账；`patrol.event_gate` 边沿去重，同画面/同结论不重复写事件/审计/播报，报告 `no_new_events` |
| `kitchen/state.py` | 双模式跨帧状态机（核心机制） |
| `kitchen/events.py` | 事件模型 + SHA-256 哈希链落盘 + 复核 |
| `kitchen/board_ui.py` | 松果CAM 640×480 触屏 UI（相机优先主视图 + 窄栏 + 语音/Omni/食材池） |
| `kitchen/local_omni.py` | dev 本机 MiniCPM-o 4.5 适配（音频/帧替身/服务懒加载） |
| `kitchen/cooking.py` | 料理技能：识别 prompt + 容错解析 + 盘点 + `CookSession` + 口语指令 |
| `kitchen/nutrition_data.py` / `nutrition.py` | 82/82 食材成分、2 人份粗估 ±30%、膳食指南/DRIs 参考、家庭目标、缺口推荐 |
| `kitchen/diet_memory.py` / `diet_dialogue.py` | `diet_log.jsonl`（哈希链/0600/30 天）+ `diet_profile.json` 与营养/经验口令控制 |
| `kitchen/agent_harness.py` / `experience_memory.py` / `visual_verify.py` | 统一 SessionContext/动作注册表与循环；append-only 经验摘要；按需步骤/风险视觉复核 |
| `kitchen/relation_index.py` | P1 轻量关系索引：相似菜排序 / 同 group 食材替代提示（普通 dict，无向量库/图库） |
| `docs/HARNESS-MEMORY.md` | Harness、四类记忆、按需视觉验证的架构/边界/dev 验证 |
| `docs/NUTRITION-MEMORY.md` | 饮食记忆数据来源、估算边界、隐私/非医疗声明与验证状态 |
| `docs/CRO-AUDIT-2026-12-22-NUTRITION-MEMORY.md` | 营养记忆 UI 的 CRO 审计、修复与埋点计划 |
| `kitchen/recipes.json` | 本地菜谱库（163 道：44 道 HowToCook Unlicense + 119 道 ZaoLing clean-room 原创；确定性检索；无 UGC URL；来源见 `docs/RECIPE-LICENSES.md`） |
| `kitchen/camera.py` | 采集抽象层：统一压缩至 max_side≤800（红线，哈希缓存幂等） |
| `kitchen/briefing.py` | 每日安全简报聚合与语音脚本 |
| `docs/PITCH.md` | 申报/投稿口径文案（隐私精确口径以此为准） |
| `docs/EVAL.md` | 可复算实测数字（本机/板端 MAP/本地 LAN MiniCPM/预筛/Omni）与诚实边界 |
| `docs/LOCAL-MODEL.md` | 本地 MiniCPM 主链路与三档模型架构（LAN 本地 V/P/o） |
| `docs/DEMO-SCRIPT.md` | 唯一 3 分钟演示脚本 + 60–90 秒周冠军脚本 + 10 分钟体验路径 |
| `docs/JUDGE-QUICKSTART.md` | 评委一页复现/验证入口 |
| `docs/MODEL-CONTRIBUTION.md` | 模型贡献对照表（本地 vs 云端 vs 确定性逻辑） |
| `docs/POWER-SLEEP.md` | 闲时休眠/省电/快速唤醒设计、真机实测与诚实边界 |
| `docs/FEEDBACK-SPEC.md` | 声·光·电·屏统一反馈语言（cue 表、触发点与审计口径） |
| `docs/CONSOLE.md` | 灶灵管理台（单文件 HTML + 标准库 HTTP，6 Tab：今日看板 / 记录与报告（截图证据复核 + HTML/CSV/日报）/ 菜谱与食材 / 场景预设 / 通知与硬件 / 模拟灶灵） |
| `docs/METRICS.md` | 硬数字与口径清账唯一真源（由 `scripts/metrics_report.py` 生成） |

## 本地快速开始

```bash
cd ~/code/zaoling
# 若系统 python3 缺 pytest/Pillow/PyYAML，用 ./scripts/dev_setup.sh 或显式指定 3.12 解释器：
# PY=/opt/homebrew/opt/python@3.12/bin/python3.12
./scripts/dev_setup.sh --full                         # Mac 一键：本地模型 + 环境全查 + 全量测试 + 两条演示
# 等价手工：
pytest tests/ -q                                      # 全量质量门禁（收集/通过数以 docs/METRICS.md 与现场输出为准；含真模型 e2e 用例，需 :8081）
pytest tests/test_nutrition_memory.py tests/test_nutrition_ui_integration.py -q  # 饮食记忆内核 + UI 集成
python3 scripts/diet_memory_demo.py                   # 饮食记忆 dev 演示（无模型/无硬件依赖）
python3 scripts/relation_eval.py                      # P1 关系索引评测：覆盖/延迟/确定性/忌口/替代护栏
./misc_service/dev.sh mimic check --services          # dev 全 mimic：VLM/SenseVoice+VoxCPM2/Omni + 虚拟设备
python3 tests/smoke_local.py                          # 冒烟（需 :8081 本地模型）
python3 tests/eval_ingredients.py                     # 识别评测 → docs/EVAL.md
python3 scripts/journey_demo.py                       # 用户旅程演示（无模型依赖，证据链复核）
python3 scripts/golden_path_demo.py                   # 黄金路径 + 断网降级 + 证据链（F1/F3/F4）
python3 scripts/claims_lint.py                        # 口径守卫：隐私/效果表述 + 旧数字 + 规划当已实现
python3 scripts/review_packet.py                      # 评审证据包 docs/REVIEW-PACKET.md（--live 实测 MAP；--strict 终闸）
python3 scripts/board_preflight.py                    # 板到当天 preflight 采集（Mac 上板专属项如实 SKIP）
```

板端一键部署（后端 + 前屏 App + systemd 统一站 8770（管理台 + 手机补拍同端口），自动重启 App；可反复 apply 覆盖升级）：

```bash
./scripts/deploy_zaoling.sh --apply
# 手机/电脑统一服务：http://192.168.31.186:8770/（管理台） · 独立手机补拍页：http://192.168.31.186:8770/capture
```

清理历史 events/audit/ui_events 里重复、无意义的巡检轮次（**在 Mac 上拉回清理再回传**，不要在 64MB 板端解析 8MB JSON；脚本默认 dry-run，`--apply` 先备份 `*.clean-<ts>.bak` 再原子替换并校验哈希链）：

```bash
python3 scripts/clean_board_logs.py           # 只预览将清理多少行
python3 scripts/clean_board_logs.py --apply   # 暂停 App→拉回清理→回传→恢复并校验
# 已有本地副本时可直接清：python3 scripts/clean_logs.py --data-dir <dir> --apply
```

板端（真机 qa 冒烟）：

```bash
ssh camai 'cd /maixapp/zaoling && KITCHEN_ENV=qa \
  python3 scripts/board_run.py --env-file /root/.config/zaoling/map.env \
  --rounds 1 --targets stove,sink,person --no-push'
```

局域网本地 MiniCPM-V（不依赖 MAP 云）：

```bash
# Mac 上启动本机 llama.cpp → LAN 桥
python3 scripts/lan_local_vlm.py serve --port 18081
# 板端指向 Mac 局域网 IP；私网地址不会携带 MAP_API_KEY
ssh camai 'cd /maixapp/zaoling && KITCHEN_ENV=qa \
  MAP_API_BASE=http://<mac-lan-ip>:18081/v1 MAP_MODEL=MiniCPM-V-4_7-1B-Q4_K_M.gguf \
  python3 scripts/board_run.py --rounds 1 --targets stove,person --no-push'
```

隐私口径以 `docs/PITCH.md` §0.1 为准（判定本地闭环；推理帧按配置走 MAP 或局域网本地 MiniCPM-V；**非连续录像、只在判定时刻抓单帧**）；对外表述由 `python3 scripts/claims_lint.py` 守门。

## 已知限制（诚实清单）

- 识别样本小（3 张公开图 + 真板帧）：真实厨房已做小样本（灶台视角关火态 + 灶台旁线缆视角，见 `docs/EVAL.md`）；历史板端审计（822 轮/45.3h）给出 unknown 3.53%/目标 3.68%，但**场景以办公桌为主，真实厨房 6 场景×≥10 帧标签化动态评测仍未完成**；24h soak 未满时长；真机内置麦声学打断待复测；
- 菜谱库 163 道；常见食材池 82/82 覆盖（ratio 1.0）、演示高频 20 样全 ≥2 道（`python3 scripts/coverage_report.py` 可复算），其余部分匹配兜底；
- 单块板只有厨房一个机位，扩展位（窗/门）需后续板卡；
- 「离开厨房」模式目前靠语音/触屏切换，板端建议接门磁/地理围栏做自动切换（旧口令「我出门了」兼容保留）；
- 手机端当前仅实现补拍/只读回看；手机远程确认（规划中，当前仅设备旁语音/触屏确认）（`PITCH.md` §3.1）；
- 本地 MiniCPM-V 单样本延迟约 8.5s/帧，且偶发结构化漂移（已如实记录在 `EVAL.md`）；
- 闲时省电尚无 USB 功率计瓦数/1 小时长稳；默认休眠保留 ASR 以支持语音唤醒（更深省电需 `--idle-sleep-audio`，仅触摸唤醒）；真机基准的巡检判定用固定 safe 假分析隔离模型耗时（见 `POWER-SLEEP.md`）；
- 安全线只做辅助留痕，不能替代燃气报警器与法定检查。