# 灶灵 ZaoLing · 一块板，三种模式

**松果 CAM 上的三模式厨房智能体：灶台哨兵（巡检）+ 灶台私厨（烹饪）+ 带上下文的 AI 自由问答（语音模式）** · MiniCPM 火种计划 S2 · 智能硬件赛道

> **离开厨房替你盯灶台，回到厨房教你开小灶，随时开口还能带上下文自由问。**
> 一块 640×480 触屏的松果 CAM，把「看 → 判 → 做 → 留痕」跑成真机闭环：
> **MiniCPM-V 看画面 → 在家/离开双状态时序状态机做决策 → 语音 / 屏幕 / 推送执行 → SHA-256 哈希链留痕。**
> 看不清或断网不猜：报 `unknown` 转人工，绝不假报 `safe`。

<p align="center">
  <img src="assets/demo/board_patrol_ui.png" width="46%" alt="真板巡检页：灶台哨兵"/>
  &nbsp;
  <img src="data/board_nutrition_ui.png" width="46%" alt="真板菜谱页：灶台私厨与今日粗估条"/>
</p>
<p align="center"><sub>真板 <code>maixcam2-943c</code> 640×480 实机渲染：左 · 巡检页（灶台哨兵）；右 · 菜谱页「今日粗估」条（灶台私厨）。更多真机界面见 <code>assets/demo/</code>。</sub></p>

| 项 | 内容 |
|---|---|
| 赛事 | MiniCPM 火种计划 S2 · 智能硬件赛道（2026.12.11–2027.01.15） |
| 硬件 | 松果 CAM AI 开发板（摄像头 / 640×480 触屏 / 麦克风 / 扬声器 / 按键） |
| 当前状态 | **真板已部署验收**（`maixcam2-943c`，`qa` profile；launcher、8770 管理台/手机补拍、Omni、语音在线） |
| 仓库与许可 | 公开仓库 [JaceHo/zaoling](https://github.com/JaceHo/zaoling) · MIT（`LICENSE`） |
| 硬数字唯一真源 | [`docs/METRICS.md`](docs/METRICS.md)（`scripts/metrics_report.py` 自动生成；本页不手写散落计数） |
| 先看这四份 | [`docs/JUDGE-QUICKSTART.md`](docs/JUDGE-QUICKSTART.md) · [`docs/EVAL.md`](docs/EVAL.md) · [`docs/PITCH.md`](docs/PITCH.md) · [`docs/METRICS.md`](docs/METRICS.md) |

## 30 秒看懂：对齐官方初审与终评口径

| 官方口径 | 灶灵给出的答案 | 可复算证据 |
|---|---|---|
| 硬件真参与 | 松果 CAM 摄像头、触屏、麦克风、扬声器全部在真机主链路里；板端部署 + 真机巡检/做菜/省电/自恢复实测 | `data/board_evidence.json`（`hostkind=board`）、`docs/EVAL.md`、`scripts/board_preflight.py` |
| 模型贡献明确 | **MiniCPM-V 4.7-1B** 逐帧判定 → 结构化 JSON → 状态机后续动作；**MiniCPM-o** 语音模式实时问答（连续追问，声学打断待复测）；**VoxCPM2** 播报；支持 **LAN 本地 MiniCPM-V 4.7-1B**；`model_contrib` 逐轮记录 | `kitchen/vision.py`、`kitchen/state.py`、`docs/MODEL-CONTRIBUTION.md`、`data/lan_local_vlm_board.json` |
| 场景具体、结果可验证 | 两个黄金闭环：**灶台哨兵**（人不在 + 灶热 → warn → danger → 喊话/推送）+ **灶台私厨**（盘点 → 确认 → 推荐 → 分步/计时） | `scripts/golden_path_demo.py`、`scripts/board_run.py`、`docs/EVAL.md` |
| 过程可查、材料可复现 | 公开仓库 / 测试与数字真源 / 口径守卫 / 评审证据包 / 原始失败证据保留 | `docs/METRICS.md`、`scripts/claims_lint.py`、`docs/REVIEW-PACKET.md` |
| 终评 · 成熟度与质量 | 板端 MAP p50 1.29s / max 1.62s；预筛省 58.3–75.0%（历史 94.3%）；看门狗 3.523s 自恢复；OOM 修复；断网 → unknown | `docs/EVAL.md`、`data/board_watchdog_restart_test.json`、`data/board_soak.json` |
| 终评 · 传播与创新 | 一句钩子「一块板，三种模式」；机制「离画框 ≠ 离开厨房」；「先盘点后推荐」；「unknown 不猜」；哈希链证据 | `docs/PITCH.md`、`docs/DEMO-SCRIPT.md`、`video/` |

> 演示素材现状：真板界面截图已入库；3 分钟视频当前为 **170s 分镜草稿** `video/zaoling_demo_animatic_draft.mp4`，真板实拍成片待补（不拿草稿冒充终稿）。

## 它能做什么（效果）

- **巡检模式 · 灶台哨兵（安全）**：语音「我出门了」或定时触发 → 同一帧看灶热 / 灶台与器具 / 人在场 → 双模式时序状态机 → `safe → warn → danger` 分级动作（屏幕、语音喊话、手机推送、可扩展联动）→ 事件写 SHA-256 哈希链。
- **烹饪模式 · 灶台私厨（料理）**：台面拍一下 + 手机/板载补拍冰箱 → 食材池确认 → 本地菜谱库推荐 2 道 → 分步语音/步骤卡/计时；支持「下一步 / 重复 / 换一道 / 换一道类似的 / 没有西红柿怎么办」。
- **语音模式 · 带上下文的 AI 自由问答**：顶栏「语音」或口令「问AI / 小灵…」进入；结合当前页面 / 菜品 / 步骤 / 食材 / 计时 / 巡检结果 / 家庭口味 / 最近记录等上下文自由问答（不限菜谱，也可问天气、常识、闲聊）；主屏左侧保持实时画面，右栏显示你问 / 灶灵回答 / 提示 / 记忆摘要；点返回或空闲约 25s 自动回进入前的巡检/烹饪模式；首次启动弹一次三模式引导卡。
- **家庭饮食记忆**：做菜完成或明确说「开饭 / 记一下这顿」才记账；今日/本周营养粗估、缺口推荐、份数修改、删除/清空；**只做日常粗估 ±30%，非医疗建议**。
- **切页不脱岗**：烹饪页、复盘页与语音模式期间后台巡检继续（复用主线程实时台面帧，不二次占相机）；安全告警以全局告警条显示，语音模式进行中则语音暂存、结束后补播。
- **闲时省电**：默认 30s 降亮 / 90s 熄屏；触摸、语音、告警、计时到点秒级恢复；`unknown / warn / danger`、做菜计时、语音模式活跃时不休眠。
- **可解释、可删除**：`model_contrib` 记录每轮视觉/预筛/本地 CV/音频接口的贡献；四类记忆本地存储、哈希链可验、可清空；不保存原始音频/连续视频。

### 真机实测数字（详情与边界见 `docs/METRICS.md` / `docs/EVAL.md`）

| 指标 | 数值 | 口径与边界 |
|---|---|---|
| 板端 MAP MiniCPM-V-4.7-1B | **3/3 成功，p50 1.29s，max 1.62s** | 含网络请求；`data/map_latency.json` |
| 预筛省 VLM 调用（真实厨房静态） | **12→5（58.3%）** · **12→3（75.0%）** | 16×16 帧差复用旧判定；`data/board_prefilter_bench.json` / `kitchen_real_prefilter_stove_view.json` |
| 历史巡检审计 | **822 轮 / 45.3h；unknown 3.53%（目标 3.68%）；预筛 2277→129（94.3%）** | `data/board_dynamic_eval.json`；**历史场景以办公桌为主，不是真实厨房 6 场景动态评测** |
| 看门狗 `kill -9` 自恢复 | **3.523s 恢复（≤10s）** | 写 `/tmp/run_app.txt` + 重启 launcher；`data/board_watchdog_restart_test.json` |
| 长稳 soak + OOM 修复 | post-fix 294s SMOKE：**console 0 失败、可用内存 min 81.7MB、App 重启 0、stale 0**；pre-fix 曾内存 9.4MB / console 失败 14 | `data/board_soak.json`；**24h soak 板端运行中，未满 24h** |
| 闲时省电 | 背光 **49.47→24.21→0**；触摸/语音唤醒 **156 / 267ms**；CPU 忙占比 **32.94%→20.03%** | 无功率计，不写瓦数；`data/board_power_test.json` |
| 本地菜谱检索 | **163 道菜谱；82/82 食材池；检索平均 26.57ms / p95 43.7ms（板端）** | 确定性检索，不含 VLM/网络；`docs/METRICS.md` |
| 全量质量门禁 | `pytest tests/ -q`（收集/通过数见 `docs/METRICS.md`）· `claims_lint.py` · `coverage_report.py` · `review_packet.py` | 统一由 `docs/METRICS.md` 与 `docs/REVIEW-PACKET.md` 记账 |

## 架构：模型负责理解，程序负责规则，硬件负责现场

```
松果 CAM 640×480（摄像头 / 触屏 / 麦 / 扬声器 / 按键）
  采集
   ├─ 16×16 帧差预筛：静止帧复用旧判定；max_reuse_sec=60 到期强制重判
   ├─ 本地 SenseVoice ASR + YOLO11 Pose 人在场旁证
   └─ MiniCPM-V 4.7-1B（MAP 或 LAN 本地）→ 结构化 JSON（灶热 / 器具 / 人在场）
  理解与表达
   ├─ 语音模式：带上下文的 AI 自由问答（MiniCPM-o 4.5 / 5.5 实时问答，主屏右栏助手，连续追问）
   ├─ VoxCPM2 播报（TTS 持久缓存 + 本地提示音兜底）
   └─ 本地菜谱库 163 道 + 营养粗估（确定性检索；模型只做表达，不编步骤）
  决策与留痕（确定性）
   ├─ 双模式时序状态机：away / home × 灶热 × 人在场 + 30s / 60s 宽限
   ├─ 全局告警条 / 语音 / 推送 / 可扩展联动；事件 SHA-256 哈希链 JSONL
   └─ 四类记忆本地闭环：factual / working / episodic / procedural（无向量库）
  呈现与交互
   └─ 640×480 触屏 UI · 8770 管理台 + /capture 手机补拍 · 飞书/Server酱/WxPusher
```

三条职责红线（也是所有演示与文档遵守的边界）：

1. **生成归模型，规则归程序**：自然语言理解、画面判断交给 MiniCPM；时间宽限、状态机、份量核算、哈希链、隐私删除由确定性代码负责。
2. **模型可以很近，但不替人签字**：告警确认、营养记账、手机远程确认都保留人确认；`unknown` 不猜、不强行补一个结果。
3. **先本地、可降级**：视觉可走 LAN 本地 MiniCPM-V；断网时状态机继续计时，屏幕/提示音本地告警，事件 `unknown` 转人工；不伪造 `safe`。

## 两个黄金场景

### 1) 灶台哨兵：离开厨房 + 灶热 + 无人

| 信号 / 条件 | 状态与动作 |
|---|---|
| `person_present` 在画面中可见 | **safe**（最高优先级：视觉是实时信号，模式是陈旧标签） |
| `away + 灶热 + 无人` | `warn`，留 **30s** 折返宽限；超窗升 `danger` → 语音喊话 + 屏幕 + 手机推送 |
| `home + 灶热 + 无人` | `warn`，留 **60s** 未归宽限；超窗升 `danger` |
| VLM 失败 / 解析失败 / 断网 | **`unknown` 转人工**，屏幕与提示音本地兜底；绝不假报 `safe` |
| 「我在这里」/ 设备旁触屏确认 | 确认窗口内降级 `safe`（人在环路；手机远程确认规划中） |

> `away` = 离开厨房 / 无人值守；旧语音口令「我出门了」仅作输入兼容保留。设计背景：NFPA 2017–2021 年均，烹饪火灾占住宅火灾 49%、死亡 18%，其中约 48% 与无人看管相关。

### 2) 灶台私厨：先盘点，后推荐，再开火

```
拍一下（固定机位台面帧 + 手机/板载补拍冰箱多帧合并）
  → 食材池确认（可语音增删）
  → 本地菜谱库检索推荐 2 道（推荐先于拿菜，不马后炮）
  → 分步语音 + 640×480 步骤卡 + 计时；可打断：下一步 / 重复 / 换一道 / 换一道类似的
  → 做完确认「开饭 / 记一下这顿」→ 粗估营养 → 缺口推荐下一顿
```

- 推荐态说「换一道类似的 / 换个差不多的 / 还有类似的吗」：普通 dict 关系索引按食材/标签重叠轮换（最多 5 轮；做菜中不静默换菜；写审计链）。
- 说「没有西红柿怎么办 / 西红柿可以用什么代替」：只给同食材组共现替代提示（「本地菜谱搭配建议，不是营养等价」），不改食材池、不改步骤文字。

## 它和普通菜谱 App / 通用语音助手有什么不同

| 常见形态 | 灶灵的做法 |
|---|---|
| 通用语音助手：回答完就结束 | MiniCPM 判定 → 状态机 → 语音/屏/推送动作 → 哈希链审计；每轮 `model_contrib` 可查 |
| 菜谱 App：单次推荐 | 台面感知 → 食材池确认 → 推荐 → 分步/计时 → 饮食记忆 → 缺口推荐；做菜中切页安全巡检不脱岗 |
| 普通摄像头：连续录像 / 只记录 | **非连续录像**：只在判定时刻抓单帧；本地状态机决定动作；`unknown` 不猜；原始视频不入公开仓 |
| 通用 Agent 记忆：上向量库 | 四类记忆用紧凑对象/规则/哈希链；常做菜 14 天半衰期、动作记忆只存聚合计数、按页面裁剪可行动作，无需向量数据库 |

## Agent Harness 与四类记忆（dev 已验证）

既有确定性模块外只有一层薄 `KitchenAgentHarness`：`SessionContext` 汇总页面/模式/风险/当前菜与步骤/食材池/档案/今日粗估/偏好/经验摘要；动作注册表统一 `start_cook / cook_next / log_meal / gap_recommend / acknowledge_alert / verify_visual / remember_experience`，每轮 `observe → decide → act → verify → remember`。

- **factual**：忌口偏好与家庭档案；**working**：SessionContext / CookSession；**episodic**：`diet_log.jsonl` + append-only `experience_log.jsonl`（SHA-256 链、0600、可清空）；**procedural**：`recipes.json`。
- **按需视觉验证**：只在步骤切换、用户说完成、巡检风险变化时触发后台单飞 VLM；失败/缺帧诚实返回 skipped/error，不伪造确认。
- **经验记忆**：常做菜按 14 天半衰期加权（偏好变化 90 天窗口 + 30 天半衰期），只截断派生视图、不改 append-only 哈希链；Action Memory 从审计与 UI 事件派生聚合计数，只存聚合、不存原文/音频/照片。
- **关系索引**：`kitchen/relation_index.py` 普通 dict（食材→菜、标签→菜、共现计数），158 道规模启动构建 <50ms、单次查询 <5ms（评测见 `scripts/relation_eval.py`；当前菜谱库为 163 道）。细节见 [`docs/HARNESS-MEMORY.md`](docs/HARNESS-MEMORY.md)。

## 模型分工（dev / qa / prod）

| 能力 | dev（Mac 本机） | qa（松果 CAM 实机） | prod（评审冻结） |
|---|---|---|---|
| 视觉 VLM | 本地 llama.cpp :8081 `MiniCPM-V-4_7-1B-Q4_K_M` | 官方 MAP `MiniCPM-V-4.7-1B`；可显式覆写为 **LAN 本地 MiniCPM-V 4.7-1B** | MAP API，缺 `MAP_API_BASE`/`MAP_MODEL` 拒绝启动 |
| 语音输入 | 本地 SenseVoiceSmall ONNX | 板端本地 `maix.sensevoice` | 同 qa |
| 语音播报 | 本地 VoxCPM2 :8095 | MAP VoxCPM2 + TTS 缓存 / 本地提示音兜底 | 同 qa |
| 语音模式（带上下文的 AI 自由问答） | 本地 MiniCPM-o 4.5 GGUF | MAP MiniCPM-o Realtime；失败留灶灵 UI，自动回原模式，不切换预装应用 | 同 qa |
| 语音问答与打断 | 顺序多轮真板实测；本地近端 VAD（固定 160ms AEC + 参考能量归一化门控 + 300–500ms 持续语音 + 1.5–2s 假打断恢复）+ `force_listen` 停播重放已接入；QA USB 输入 3 轮通过；**近端输入路径支持随时打断；内置麦声学路径复测中**（`docs/EVAL.md`） | 同左；**近端输入路径支持随时打断；内置麦声学路径复测中**（`docs/EVAL.md`） | 同 qa |
| 本地 CV 旁证 | 夹具/可模拟 | 板端 `yolo11s_pose.mud` 仅报人在场旁证，失败回退云 VLM | 同 qa |
| 预筛 | 16×16 帧差 `PrefilterState`（`max_reuse_sec=60` 到期强制重判） | 同左 | 同 qa |

## 5 分钟快速复现

```bash
cd ~/code/zaoling
./scripts/dev_setup.sh --full        # Mac 一键：本地模型 + 环境全查 + 全量测试 + 两条演示
# 等价手工（Python 缺 pytest/Pillow/PyYAML 时用 ./scripts/dev_setup.sh 或 3.12 解释器）
python3 scripts/claims_lint.py       # 对外口径守卫
python3 scripts/golden_path_demo.py  # 黄金路径：判定→动作→断网 unknown→哈希链
python3 scripts/journey_demo.py      # 用户旅程演示
python3 scripts/review_packet.py     # 评审证据包 docs/REVIEW-PACKET.md（--strict 终闸）
pytest tests/ -q                     # 全量测试；数字以 docs/METRICS.md 与现场输出为准
```

**真机 qa 一轮冒烟**（板在线时）：

```bash
ssh camai 'cd /maixapp/zaoling && KITCHEN_ENV=qa \
  python3 scripts/board_run.py --env-file /root/.config/zaoling/map.env \
  --rounds 1 --targets stove,sink,person --no-push'
```

**LAN 本地 MiniCPM-V（不依赖 MAP 云）**：

```bash
python3 scripts/lan_local_vlm.py serve --port 18081
ssh camai 'cd /maixapp/zaoling && KITCHEN_ENV=qa \
  MAP_API_BASE=http://<mac-lan-ip>:18081/v1 MAP_MODEL=MiniCPM-V-4_7-1B-Q4_K_M.gguf \
  python3 scripts/board_run.py --rounds 1 --targets stove,person --no-push'
```

**板端一键部署**（后端 + 前屏 App + systemd 统一站 8770，管理台与手机补拍同端口）：

```bash
./scripts/deploy_zaoling.sh --apply
# 管理台：http://<板端局域网IP>:8770/  · 手机补拍：http://<板端局域网IP>:8770/capture
```

## 文档与代码地图

| 入口 | 用途 |
|---|---|
| [`docs/JUDGE-QUICKSTART.md`](docs/JUDGE-QUICKSTART.md) | 评委一页纸：5 分钟 Mac 复现 + 真机 1 分钟验收 + 证据索引 |
| [`docs/EVAL.md`](docs/EVAL.md) | 可复算实测数字与诚实边界（含真板 MAP / 预筛 / 离线 / 省电 / W2/W6） |
| [`docs/METRICS.md`](docs/METRICS.md) | 硬数字与口径清账唯一真源（脚本自动生成） |
| [`docs/PITCH.md`](docs/PITCH.md) | 申报/投稿口径与隐私精确口径（§0.1） |
| [`docs/MODEL-CONTRIBUTION.md`](docs/MODEL-CONTRIBUTION.md) / [`docs/LOCAL-MODEL.md`](docs/LOCAL-MODEL.md) | 模型贡献对照；本地 MiniCPM 三档架构 |
| [`docs/HARNESS-MEMORY.md`](docs/HARNESS-MEMORY.md) | Harness、四类记忆、按需视觉验证与 dev 验证 |
| [`docs/THREE-MODES.md`](docs/THREE-MODES.md) | 三模式（巡检/烹饪/语音）界面、自动返回、首用引导、上下文记忆与埋点 |
| [`docs/NUTRITION-MEMORY.md`](docs/NUTRITION-MEMORY.md) | 饮食记忆数据来源、估算边界、隐私/非医疗声明 |
| [`docs/POWER-SLEEP.md`](docs/POWER-SLEEP.md) / [`docs/FEEDBACK-SPEC.md`](docs/FEEDBACK-SPEC.md) / [`docs/CONSOLE.md`](docs/CONSOLE.md) | 省电与快速唤醒；声光电屏反馈规范；8770 管理台 |
| [`docs/DEMO-SCRIPT.md`](docs/DEMO-SCRIPT.md) / [`docs/SUBMISSION-READINESS-2026-12-23.md`](docs/SUBMISSION-READINESS-2026-12-23.md) | 演示脚本与分镜；淘汰阶段复审与提交总表 |
| `kitchen/` | `vision.py`（MiniCPM-V JSON）、`patrol.py`（巡检编排/预筛/旁证）、`state.py`（双模式状态机）、`prefilter.py`、`briefing.py`、`camera.py`、`board_ui.py`（640×480 三模式 UI）、`omni_realtime.py`、`cooking.py`、`nutrition.py`、`diet_memory.py`、`agent_harness.py`、`experience_memory.py`、`relation_index.py`、`events.py`（哈希链）、`console.py` |
| `kitchen/recipes.json` | 本地菜谱库（163 道：44 道 HowToCook Unlicense + 119 道 ZaoLing clean-room 原创；无 UGC URL；来源见 `docs/RECIPE-LICENSES.md`） |
| `scripts/` | `board_run.py`、`board_preflight.py`、`board_dynamic_eval.py`、`board_watchdog.py`、`board_soak.py`、`metrics_report.py`、`coverage_report.py`、`claims_lint.py`、`review_packet.py`、`relation_eval.py`、`deploy_zaoling.sh` |
| `assets/demo/` · `data/board_nutrition_ui.png` | 真板/管理台/手机页面截图；`data/*.json` 为真板证据（audit 原图不进公开仓） |
| `video/zaoling_demo_animatic_draft.mp4` | 170s 分镜草稿（真拍成片待补）；镜头表见 `video/SHOTLIST.md` |

## 已知限制（诚实清单）

- 语音打断口径：**近端输入路径支持随时打断；内置麦声学路径复测中**。真板内置麦连续 3 轮声学打断（AEC 正确锁定 → 真声触发 → EV 打断 → 重放 → 匹配新回答）、纯回声 12–30s 零误触与咳嗽/噪声不误触全部通过前，不升级为无条件承诺。
- 识别样本仍小：真实厨房有静态小样本；**历史板端审计（822 轮/45.3h，unknown 3.53%）场景以办公桌为主，真实厨房 6 场景×≥10 帧标签化动态评测仍未完成**；24h soak 运行中未满时长；**近端输入路径支持随时打断；内置麦声学路径复测中**。
- 菜谱库 163 道；常见食材池 82/82 覆盖，演示高频 20 样都有 ≥2 道（`python3 scripts/coverage_report.py` 可复算），其余部分按匹配兜底。
- 单块板只有厨房一个机位；扩展位（窗/门）需后续板卡；away 目前靠语音/触屏切换，门磁/地理围栏是建议扩展。
- 手机端当前仅补拍/只读回看；**手机远程确认规划中**，当前仅设备旁语音/触屏确认（`docs/PITCH.md` §3.1）。
- 本地 MiniCPM-V 单样本延迟约 8.5s/帧，偶发结构化漂移已如实记录在 `docs/EVAL.md`。
- 闲时省电无 USB 功率计瓦数/1 小时长稳；默认休眠保留 ASR 支持语音唤醒；更深省电 `--idle-sleep-audio` 仅触摸唤醒；省电基准用固定 safe 假分析隔离模型耗时（`docs/POWER-SLEEP.md`）。
- 安全线只做辅助留痕，**不能替代燃气报警器与法定检查**；营养数值只做日常粗估（±30%），非医疗建议。

## 隐私口径与许可

> **隐私精确口径**以 [`docs/PITCH.md`](docs/PITCH.md) §0.1 为准：判定与状态机本地闭环；视觉推理帧按配置走 MAP API 或局域网本地 MiniCPM-V；**非连续录像、只在判定时刻抓单帧**；出网内容仅限推理帧 + 结构化事件（类型/时间/SHA-256 哈希）；不存原始视频流；断网仍能本地告警。对外表述由 `python3 scripts/claims_lint.py` 守门。

- 代码与文档：MIT（见 `LICENSE`）；第三方模型遵守各自协议（MiniCPM 系列、VoxCPM2、SenseVoice、YOLO11 等，商用前自查）。
- 菜谱来源：HowToCook Unlicense + ZaoLing clean-room 原创，明细见 `docs/RECIPE-LICENSES.md`；音频/照片证据只在本地板端，公开仓仅保留聚合统计与真机截图。
- 设计参考：Stovyn 的「You left with the stove on」独立场景、NFPA 住宅烹饪火灾统计；OpenBMB 火种计划 S2 官方评审口径与 S1 公开获奖实践（家庭视觉助手降本、ESP32 塔台雷达等）。