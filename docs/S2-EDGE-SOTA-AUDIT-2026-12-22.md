# 灶灵 ZaoLing · S2 边端使用 SOTA 审计（2026-12-22）

> 审计对象：`/Users/jace/code/zaoling`（松果CAM `maixcam2-943c`，品牌 灶灵 ZaoLing）
> 代码基线：HEAD `4fd5172`；工作区另有并行未提交改动（品牌/测试等），本审计只新增本文档，未改代码。
> 审计方法：按 `sota` skill 做能力路由；本地/在线技能库无「松果CAM 边端竞赛审计」专用技能，按 S5 以自有 SOTA 方法执行——**S2 初审三条（硬件参与且模型贡献明确 / 场景具体且任务结果可验证 / 过程可查且材料可复现）× 终评四维（模型相关性 / 案例成熟度与质量 / 传播价值 / 创新性）**，逐条对照源码与真板证据。

> **2026-12-23 复审注记（本文件数字为 12-22 历史快照）**：P0-1 已落地——`kitchen/board_ui.py` 在烹饪页/Omni/复盘页后台继续巡检（复用主线程实时台面帧，不二次开相机），新增全局告警条与 Omni 活跃期语音暂存补播（`tests/test_background_patrol.py`）。P0-2 预筛最大复用已落地（`max_reuse_sec=60`，到期强制重判并记 `forced_reason=max_age`）。P0-3 对外口径与材料已刷新：声纹旁证标 roadmap、barge-in 按「QA USB 路径通过 + 内置麦待复测」、GitHub 已公开、分镜草稿已生成、测试数由 `docs/METRICS.md` 现场采集。P1-4 已加 `report.model_contrib` 记录视觉/预筛/本地旁证/音频接口贡献。其余 P1/P2 与逐项状态见 `docs/SUBMISSION-READINESS-2026-12-23.md`。

## 0. 总裁决

**硬件与模型链路已够到 S2 门槛；真正拦奖的不是「模型不够多」，而是「闭环讲不圆 + 证据材料不自洽 + 边端长稳没闭环」。**

- **当前最强项（保留）**：真实松果CAM 相机/触屏/麦克风/扬声器/背光省电 + 本地 SenseVoice 语音、YOLO11-Pose 人在场旁证、16×16 预筛；MiniCPM-V 4.7-1B 同帧三目标判定 → 时序状态机 → 屏幕/语音/推送/SHA-256 事件链；断网 `unknown` 不假报 safe；MiniCPM-o 4.5 实时问答；158 道本地确定性菜谱。
- **最致命的 3 个 P0**：
  1. **「巡检 + 烹饪」当前是两个互斥页面**：切到烹饪页或开 Omni 后巡检停摆（`kitchen/board_ui.py:4598`），「边做菜边看锅」的闭环实际不成立。
  2. **预筛没有最大复用时长**：静止画面可无限复用旧 `normal` 判定（`kitchen/prefilter.py:111`），安全时序缺少「定期强制重判」保底。
  3. **对外口径/材料与最新代码漂移**：声纹旁证未接板端真实链路、`全双工可打断` 与 `EVAL` 未测项冲突、`REVIEW-PACKET` 仍是旧 commit/1595 例而当前已收集 1803 例——直接踩初审「过程可查且材料可复现」。
- **结论**：修完 3 个 P0 + 补真实动态评测与长稳，S2 初审稳过、终评有争奖相；不修 P0 只堆功能，终评会被问穿「同一块板两个专家」和「7×24 常驻」。

---

## 1. 把「巡检 + 烹饪」闭环讲透

### 1.1 一句话主线

**不是「一块板装了巡检 App 和菜谱 App」，而是「同一个厨房时序智能体」：一只共享相机、一套跨帧状态机、一条哈希事件链，安全看护与料理教学接力完成。**

- **离家**：板子自己盯灶台（机器触发、机器判定、机器处置）；
- **回家**：人只说一句「今晚吃什么」，板子识别食材 → 核对 → 推荐 → 分步教；
- **做菜中**：同一只眼继续看锅——人离开灶台就告警，火候不懂就问 MiniCPM-o。

**「闭环」的判定标准**：切页面、说话、做菜都不让安全链路断掉；事件能从语音/屏幕/推送任一动作回溯到同一条模型判定与证据帧。

### 1.2 一条 90 秒用户时序（视频/答辩共用）

| 时序 | 用户动作 | 边端设备做什么 | 对应模型/动作 |
|---|---|---|---|
| 0–25s 离家 | 点「切到离家」后离开 | 20s 巡检一轮；同帧拍灶台/水槽/人；away + 灶热 + 无人 → 先宽限，超窗升 danger | MiniCPM-V 判定 → 时序状态机 → `screen_alert` + `voice_callout` + push；SHA-256 事件链；说「我在这里」撤销 |
| 25–60s 回家做饭 | 语音「今晚吃什么」切烹饪；台面扫一眼 / 手机补图 / 随口说「还有西红柿、鸡蛋」 | 实时帧识别入统一食材池；用户点选核对并确认；本地检索 4 道菜；开始教学 | MiniCPM-V 识食材 → 统一食材池 + 手机/语音三源合并 → 确定性菜谱 158 道 |
| 60–90s 边做边问 | 「下一步」；问「鸡蛋要煎多久？」；中途走开找调料 | 计时/步骤播报；Omni 语音问答；**巡检不以页面/问答为转移继续看护**（P0-1 修后成立） | MiniCPM-o 4.5 → 语音/对话卡；巡检状态机 → 若灶热且人离画框超窗 → 告警抢回注意力；复盘页可查带图时间线 + replay |

> 注：当前实现只有第一幕与第二幕能连贯走完；第三幕「做菜时巡检仍看护」被 P0-1 阻断，这是本次审计最该先补的闭环断点。

### 1.3 初审三条 × 四维自评

| 维度 | 现有硬证据 | 审计判定 | 补强项 |
|---|---|---|---|
| 初审① 硬件参与 + 模型贡献明确 | 真板 10 项自检 PASS（`data/board_evidence.json`）；真实帧上云判定驱动屏幕/语音/推送；SenseVoice 语音入池；YOLO11 补位（`data/board_offline_failure.json`） | **基本达标**，但「边端本地贡献」在产品界面/报告里不可见，且声纹旁证口径超前 | P0-3、P1-4 |
| 初审② 场景具体 + 结果可验证 | 真实厨房灶台/水槽/置物架视角；MAP 3/3 成功 p50 1.29s / max 1.62s；离线 unknown 不假报 safe | **有真场景但证据偏静态小样本**；切烹饪/Omni 巡检停摆让「闭环结果」不可复现 | P0-1、P1-1、P1-2 |
| 初审③ 过程可查 + 材料可复现 | 事件哈希链 + replay + 复盘页 + 一键脚本 | **材料漂移**：`REVIEW-PACKET.md` 仍 `f7e6039`/1595 例；当前工作区 `pytest --collect-only` 已 1803 例；`EVAL.md:14` 与 §4 回声口径冲突 | P0-3 |
| 终评·模型相关性 | MiniCPM-V 4.7-1B（默认视觉）、MiniCPM-o 4.5（实时问答）、MiniCPM-V 4.6（LAN 可选）均为 MiniCPM 系 | 强；但默认视觉是 MAP 云 API，须如实讲清「边端小模型 + 云 MiniCPM 混合」而非硬说板上跑大模型 | P1-4 |
| 终评·成熟度与质量 | 预筛省调用 58.3%–75.0%；断网降级；触屏 44px；省电唤醒 156/267ms | 单点强，**长稳/资源降级/崩溃自恢复缺失** | P0-1、P0-2、P1-1、P1-2 |
| 终评·传播价值 | 「离家盯灶 / 回家开小灶」双幕强记忆点；One camera, two skills | 有爆点；视频若只有割裂演示会被看穿，必须拍「做菜时离开灶台 → 板子喊你」 | P0-1 修后按 §1.2 拍 |
| 终评·创新性 | 同帧三目标 + 跨帧状态机 + 双模式 + unknown 纪律 + 实时问答 | 创新点真；但「双技能共享状态」尚未在运行时兑现 | P0-1、P0-2 |

---

## 2. 边端设备使用的 SOTA 审计发现

### P0（影响初审/闭环成立，先修）

#### P0-1 烹饪页 / Omni 问答时巡检停摆——「巡检 + 烹饪」闭环断点
- **证据**：`kitchen/board_ui.py:4598` 发起巡检条件为 `ui.page == "patrol" and not ui.omni_state`；烹饪页与 Omni 进行中不会新开巡检轮次，只有烹饪页的 `cam_worker` 在识别食材。告警渲染/播报也默认巡检页语境，需确认全局可见。
- **S2 影响**：初审「硬件参与·模型贡献明确」和终评「创新性」都押在“一块板两个专家”上；实际是「切页即下班」。而且 `PITCH.md` 宣称 7×24 常驻 / 边做边看锅，演示时评委让用户切到烹饪页离开灶台，安全链路就没了。
- **最小改法**（不改架构，复用现有 `RealtimeCamera` 内存帧，不二次开相机）：
  1. 把巡检调度从页面条件中解耦：烹饪页、复盘页、Omni 态也按节奏跑，但允许降频（例如烹饪页 1×、Omni 时 2–3× 或本地旁证每 2s + VLM 每 20–30s）。
  2. Omni 用 `latest_jpeg()`，巡检用 `RealtimeCamera.capture()` 落同一帧内存副本，不抢相机；`_RoundCapture` 仍保持同轮三目标复用。
  3. **告警不能被 Omni 播报吃掉**：高优告警排队/打断，烹饪/Omni 页顶部显示全局告警条并唤醒屏幕；`voice_callout` 固定巡检男声（现有 `_pin_voice_mode` 可复用）。
  4. 若用户点「退出」才停止看护；`mode=away` 时禁止通过切烹饪绕过看护。
- **验收**：新增板 UI 单测——页面 `recipe` / `omni_state=active` 时推进时序，仍产生巡检事件；模拟 away+灶热+无人超窗 → 断言 `screen_alert/voice_callout` 在烹饪页与 Omni 活跃时均触发且事件上链。真板录一段「做菜中走开出画」视频。

#### P0-2 帧差预筛无最大复用时长——安全时序缺口
- **证据**：`kitchen/prefilter.py` 的 `PrefilterState.lookup/save`（111/139 行）只比 16×16 帧签名差 < 6.0 就复用旧判定，**没有 `max_age` / 最大连续跳过轮数**；`kitchen/patrol.py` 复用旧 verdict 后仍按时间推进状态机。
- **风险**：小火焰/慢沸腾/蒸汽/烟雾在 16×16 下差异可长期低于阈值；或某次误判 `normal` 后静态画面永久复用 → 安全关键路径出现“稳定假 safe”。这也回答不了评委「静止复用会不会漏慢慢烧干？」。
- **最小改法**：给 `PrefilterState` 增加 `max_reuse_sec`（建议 60s，或按轮数上限）与每 key 时间戳；到期强制分析并在 `report["prefilter"]` 记 `forced_reason: "max_age"`、`age_s`；`unknown/坏帧/首帧` 仍 fail-open。状态机照常走真实时间。
- **验收**：单测：静态帧前 N 轮跳过、超 60s 强制调用一次 VLM；`unknown` 永不缓存复用；模拟 `stove_hot` 缓慢变化必被定期重判；`data/board_prefilter_bench.json` 重跑带 `max_age_sec` 列与动态帧结果。

#### P0-3 对外口径与材料漂移——踩初审「过程可查且材料可复现」
逐项对齐，**任一「对外说已实现/实测」必须能指向真实代码路径或真板数据**：

1. **声纹旁证未接生产链路**：`PITCH.md:65`、`PROJECT.md` 写到「麦克风声纹旁证」融合；`kitchen/patrol.py:189,358` 虽接收 `audio_events`，但 `board_ui.py`/`board_run.py` 真实巡检**从未传入**，`kitchen/audio.py:25` 的 `classify_audio()` 直接返回 `[]`；`fuse(..., audio_events)` 只在单测/演示脚本出现。
   - 选一做：**A（诚实口径，今天可改）**：所有对外稿改为「音频旁证接口 + 单测已备，板端尚未接入（roadmap）」；**B（补实现）**：从板端 AudioIO/麦克风抽 VAD+频谱事件（滋滋/蜂鸣/风机）喂给 `patrol(audio_events=...)` 并在事件链留 `heard` 证据；未做前不得写进主卖点。
2. **「全双工可打断」口径过大**：`PITCH.md:75` 写「全双工可打断」；`EVAL.md:91` 明确真人插话打断/真实厨房噪声**未测**；目前只验证了自动播报回声闭环（AEC locked/delay 589ms 等，见 EVAL §4）。对外改为「支持自动播报回声自激闭环实测；真人插话打断/厨房噪声待测」或先补测再写。
3. **测试/提交包陈旧**：`docs/REVIEW-PACKET.md:3` 生成于 `2026-12-22T15:36:30`、commit `f7e6039`、写 1595 例；`docs/JUDGE-QUICKSTART.md:49`、`docs/PROJECT.md:60`、`docs/SUBMISSION-CHEATSHEET.md:25` 仍写 1595；而当前工作区 `pytest --collect-only -q` = **1803**（HEAD 基线上一轮为 1744 passed/47 skipped，工作区另有并行未提交品牌/新测）。**数字不统一是初审材料可复现的直接扣分点**。
4. **EVAL 首屏自相矛盾**：`docs/EVAL.md:14` 把 Omni 的「回声/打断/真人触控未测」并列，但 §4 已在 12-21 真板修复并验证自动播报回声闭环（AEC locked=true / delay=589ms / 4s 静默无自触发）。首屏摘要应改为「自动播报回声闭环已测；真人打断/真实厨房噪声/物理触控未测」。
5. **7×24 常驻/自动恢复无实现支撑**：`board_app/main.py` 依赖 launcher 打开，`scripts/board_run.py` 无进程守护/看门狗/内存温度降级；对外说「7×24 常驻」需至少 24h soak + 崩溃重启证据（见 P1-2）。
- **验收**：`claims_lint.py` 增加规则拦截旧计数/无证据词（如“声纹旁证已落地”“全双工可打断”无标注）；`review_packet.py --live --strict` 用最新 commit 重生成且全 PASS；全仓 `grep 1595` 归零（或由脚本动态回填）；EVAL 首屏与 §4 一致。

### P1（决定终评质量/长稳，3–5 天内补）

#### P1-1 真实厨房动态评测不足——「场景具体且结果可验证」
- **现状**：MAP 延迟用 3 张公开食材图，预筛是真实厨房**静态** 4 轮×3 目标（58.3%/75.0%），LAN 本地 VLM 只有单轮 2 目标且单样本 8.48s；EVAL 102–122 行明确真动态帧跳过率、unknown 率、并行负载未测。真实灶台视角已有水槽误报「置物架瓶罐」样本。
- **补法**：新增只读评测脚本（如 `scripts/board_eval_real.py`），在自家厨房采 6 类场景各≥10 帧：①空灶 ②正常沸腾/蒸汽 ③明火离人 ④人进出 ⑤弱光/逆光 ⑥水槽/线缆干扰。固定标签后跑默认 `MiniCPM-V-4.7-1B` + 预筛，输出：每类准确/误报/漏报（尤其 **false safe=0 目标**）/unknown 率、预筛动态跳过率、延迟 p50/p95、事件链哈希。样本帧和 JSON 入 `data/`。
- **验收**：EVAL 新增「真实厨房动态评测」表，数字可复算；不能只写“静态小样本”。

#### P1-2 边端长稳/资源保护/崩溃恢复缺失——「成熟度与质量」
- **现状**：板端可用内存 324MB/447MB（`data/board_evidence.json`，采集于 12-20）；省电 bench 仅 7.81s、2 个 dim/sleep 循环，且巡检用固定 safe 假分析（`data/board_power_test.json`、`EVAL.md:121`）；无 RSS/温度/fd 监控，无低内存降级，无 watchdog/autostart。
- **补法**：
  1. 加 `scripts/board_soak.py` 至少跑 2h（投稿前冲 24h）：20s 巡检 + 每 10min 语音唤醒 + 3min Omni + 烹饪页识别，记录 RSS、MemAvailable、摄像头错误、MAP 失败率、UI 帧间隔 p95、温度（若 `/sys/class/thermal` 可读）、进程重启次数；输出 `data/board_soak.json`。
  2. 加轻量守护：launcher 自启/`systemd`（板上有 systemctl）或 wrapper 循环，崩溃 backoff 重启；`busy_lock` 清理死 pid。
  3. 资源保护：内存低于阈值/热时降级——降预览 fps、拒绝新 Omni 会话并提示、巡检退回本地 YOLO+屏幕告警，**不静默退出**；UI/事件写 `degrade_mode`。
- **验收**：`kill -9` 后自动恢复 ≤10s 且能继续巡检；2h/24h soak 无 OOM、无无法恢复崩溃、内存无持续增长；报告含重启次数。

#### P1-3 Omni 首响应延迟与上行带宽——自然双向对话 SOTA
- **现状**：板端 ready 1.3s（UI 同跑 1.79s），首文本约 4.2s（含 1.5s 播报）；`omni_realtime.py:361-377` 每块音频 `send_input` 都附整张 JPEG，`_send_loop`（732-757 行）在 Wi-Fi 上持续上行；EVAL 未给 p50/p95，真人打断/噪声未测。
- **补法**：先测 10 轮问答的「说完→首文本/首音频」p50/p95 与每轮上行字节；再做自适应视觉节流（首帧必发，之后按 `vision_interval`≈0.5–1s 或画面变化才发新帧，音频仍连续流）；卡片显示「正在听 / 思考中 / 网络慢」；烹饪页进入时允许用户点「问 AI」后预建会话降低等待。
- **验收**：单测视觉帧发送频率可配且不影响首帧；真板 10 轮 p50/p95 入 EVAL；真人打断与厨房噪声各测一轮并如实回填。

#### P1-4 边端模型贡献运行时可查——把「模型贡献明确」摆到界面与事件里
- **现状**：本地 SenseVoice、YOLO11-Pose、预筛、背光控制与云端 MiniCPM-V/o 的贡献只在文档/历史 JSON 里；运行时报告未结构化列出“本轮谁贡献了什么”，现场演示只能听讲解。
- **补法**：在 patrol 报告/事件增加 `model_contrib`：`{"prefilter": {"skipped": bool, "diff": x}, "person_probe": {"source":"local_yolo|vlm", "conflict": bool}, "asr": "sensevoice" (语音入池事件), "vision": "MiniCPM-V-4.7-1B@MAP|MiniCPM-V-4.6@LAN", "omni": "MiniCPM-o-4.5-Realtime"}`；复盘页或每日简报展示「今日本地模型补位 N 次 / 预筛省 N 次 VLM」；刷新 `data/board_evidence.json` 与 `REVIEW-PACKET` 到当前 commit。
- **验收**：golden path/真实板跑一轮后 JSON 可 grep 到 `model_contrib`；replay 与事件链字段一致；EVAL 引用同一口径。

#### P1-5 冷启动与首轮可用时延
- **现状**：相机 preopen/warmup≈0.5s、首帧预览可用；ASR 主线程加载约 12–15s（`board_run.py` / `EVAL` 口径），首轮巡检还受 MAP 网络影响；省电唤醒预览 156/267ms 已测。
- **补法**：记录并公开三项硬数字：上电/launcher 启动→首帧预览、→语音就绪、→首轮巡检报告；ASR 加载期间先让摄像头预览与触摸可用，界面显示「语音准备中」；若可行把本地 ASR 加载放异步线程（注意相机 AX 资源顺序需保持现有 preopen 约束）。
- **验收**：真板 3 次冷启动表格（中位/最大），启动阶段不冻结 UI；语音未就绪时说关键词有明确提示而非无反应。

### P2（加分/补短板）

- **P2-1 物理触屏 / 真人打断 / 真实厨房噪声**：EVAL 已诚实标未测；补真手指触屏一轮（记录热区命中/误触）、外放中真人插话打断、抽油烟机/水声环境各一轮，再把 `PITCH.md:75` 的“全双工可打断”改成有证据的表述。
- **P2-2 整机功耗计量**：当前只有背光 49.47→24.21→0、CPU busy、fps（4.66→1.06）与 7.81s bench；有 USB 功率计则测 active/dim/sleep 各 10 分钟与 24h 常驻电量，没有则明确写“未测（无功率计）”，不估算瓦数。
- **P2-3 LAN 本地 MiniCPM-V 稳定性**：真实厨房 2 目标出现 person 返回顶层 `item/hazards` 结构错位、线缆视角高置信误报「电线杂乱」；建议加 schema 归一/重试兜底、≥30 帧统计 unknown 率与 p95，定位为“隐私/局域网可选模式”，不抢默认 MAP 主链路。
- **P2-4 水槽误报与机位 ROI**：真实灶台视角把置物架瓶罐报为水槽异常；在提示词/示例加「置物架瓶罐不算水槽积水」或引导安装角度；在 `KNOWN-LIMITS`/EVAL 写清 1 个真实误报样本与后续误报率评测。

---

## 3. 7 天修复顺序（按投入产出）

1. **Day 1（半天）**：P0-3 先止血——改对外口径（声纹旁证/全双工/7×24 表述）、统一测试数、修 EVAL:14 冲突、重跑 `review_packet.py --live` 并重生成 `REVIEW-PACKET.md`。
2. **Day 1–2**：P0-1 解耦巡检调度（页面/Omni 不再停摆）+ 全局告警层 + 单测；这是视频第三幕和「同一个厨房智能体」成立的前提。
3. **Day 2**：P0-2 预筛 `max_reuse_sec=60` 强制重判 + 单测 + 重跑静态 bench。
4. **Day 3–4**：P1-1 真实厨房 6 类动态评测；P1-4 `model_contrib` 字段 + 复盘页/事件可查。
5. **Day 5–6**：P1-2 2h soak（过夜可 24h）+ watchdog/资源降级；P1-3 Omni 延迟/自适应帧率实测。
6. **Day 7**：按 §1.2 重拍 90 秒闭环视频（必须含烹饪页中途离灶触发告警 + 复盘哈希链画面），跑 `claims_lint.py` 与 `review_packet.py --live --strict`。

## 4. 本次审计的只读证据索引

- 代码：`kitchen/board_ui.py`（巡检调度 4598 行、`_RoundCapture` 1661 行、菜谱 live 识别）、`kitchen/prefilter.py`（111/139 行无 max-age）、`kitchen/patrol.py`（189/358 行 audio_events）、`kitchen/audio.py`（25 行 classify_audio 返回 []）、`kitchen/perception.py`（fuse/to_state_inputs）、`kitchen/omni_realtime.py`（361-377/732-757 行每音频块附 JPEG）、`scripts/board_run.py`、`board_app/main.py`（仅由 launcher 拉起，无守护）。
- 真板证据：`data/board_evidence.json`（12-20 10 PASS；324MB/447MB；maix 可用）、`data/map_latency.json`（3/3；p50 1.29s；max 1.62s；英文漂移 coverage 0）、`data/board_p0_p1_evidence.json`（真实厨房静态小样本；LAN 本地 VLM 单样本 8.48s 与结构漂移）、`data/board_offline_failure.json`（断网 URLError → unknown + local_yolo）、`data/board_power_test.json`（7.81s / 2 cycles / 固定 safe 假分析）。
- 文档：`docs/PITCH.md`（65、75 行）、`docs/PROJECT.md`（60 行）、`docs/EVAL.md`（14 行 vs §4 79–92 行；102–122 行未测表）、`docs/REVIEW-PACKET.md`（3/18/29/37 行）、`docs/SUBMISSION-CHEATSHEET.md`（25 行）、`docs/JUDGE-QUICKSTART.md`（49 行）。
- 当前工作区测试收集：`pytest --collect-only -q` → `1803 tests collected`（含并行未提交改动，仅用于核对材料漂移，不当作提交基线）。
---

## 5. 2026-12-23 复审销项 / 剩余差距（增补注记）

> 本节为 12-23 真板补测后的复审，不修改历史审计原文；数字以 `docs/EVAL.md`、`docs/SUBMISSION-READINESS-2026-12-23.md` 与 `data/` 证据为准。

### P0 已闭环

- **P0-1 切页/Omni 后台巡检 + 全局告警**：已实现并单测（烹饪/复盘/Omni 期间后台巡检继续，复用主线程帧；Omni 语音告警暂存补播）。
- **P0-2 预筛 `max_reuse_sec=60`**：已实现到期强制重判并记录 `forced_reason=max_age`；真板历史审计已见 cap 字段。
- **P0-3 对外口径/数字/评审包**：`claims_lint.py` PASS（19 文件）；README/PITCH/EVAL/METRICS/REVIEW-PACKET 已刷新；GitHub `JaceHo/zaoling`（原 `kitchen-agent`）已 public。

### P1 进展与仍未清项

- **P1-1 真实厨房动态评测——部分推进，未完全闭环**：
  - 新增 `scripts/board_dynamic_eval.py` + `data/board_dynamic_eval.json`：板端历史 **822 轮 / 45.3h**，巡检 unknown **34/822=3.53%**（目标 90/2447=3.68%），unknown 原因 RuntimeError 72 / URLError 9 / TimeoutError 9；预筛 **19 会话 / 2277 次目标 / 省 94.3%**；历史相邻照片帧差 797 对，动态占比 **5.1%**（阈值 6.0）。
  - **边界与剩余**：历史照片/摘要绝大多数为**办公桌/工作台**，不是真实厨房；**真实厨房 6 场景×≥10 帧标签化动态评测仍未完成**（4–8h，0 现金，需现场采帧）。不能把 5.1% 当作真实厨房动态率。
  - MAP 上游抖动如实记录：采集中出现 2 轮 `/chat/completions` 超时 → `unknown + TimeoutError`（`vlm_calls=1`），随后恢复；板端 `KITCHEN_VLM_TIMEOUT=15 / KITCHEN_VLM_RETRIES=0` 将快速失败上界压低，旧 120s×2×3 目标阻塞约 12min 的问题已缓解。
- **P1-2 长稳/看门狗——部分推进，24h 未满**：
  - 新增 `scripts/board_watchdog.py` + systemd `zaoling-watchdog.service`（interval 5s / dead-threshold 1 / 退避 5–60s / 清理死 PID busy 锁 / launcher inactive 跳过）。关键修复：launcher 启动时读取 `/tmp/run_app.txt` 立即拉起 App；不写该文件只停在桌面。真板受控 `kill -9` 实测 **3.523s 恢复（≤10s）**，`data/board_watchdog_restart_test.json`（`method=run_app_restart_launcher`，`restarts=1/failures=0`，stale lock 清理成功）。
  - 新增 `scripts/board_soak.py`。**pre-fix soak 发现真实 OOM bug**：`/api/dashboard` 每次刷新对全部 800+ 历史照片重哈希，447MB 板端管理台线程堆积，CPU 5min37s / anon-rss ~140MB 后被 OOM killer 杀掉；pre-fix 证据 `data/board_soak_pre_console_fix.json`（15 样本/206.68s/console 失败 14/内存最低 9.4MB）与 `data/board_soak_24h_pre_console_fix.json`（10 样本/466.79s/stale=1/console 失败 10/内存最低 9.1MB）。
  - 已修：`kitchen/console.py` 看板仅验证最近 12 条照片（`start_line` 保留行号），`kitchen/audit_log.py` 按 `(path,size,mtime,declared_sha)` 缓存照片哈希；`board_soak.py` 内存下限按 447MB 板带相机基线调为 50MB、console 超时 5s。修复后板端 `/api/dashboard` 实测 **1.66 / 1.50 / 1.37s**（链 872 条 ok）。
  - **剩余**：post-fix 24h soak（86400s/interval 30s）已启动但**未满 24h**；300s 基线烟测进行中；`--idle-sleep-audio` 真机声学唤醒未测；多轮 kill/退避演练可补。
- **P1-3 Omni 首响延迟/自适应视觉帧率**：仍未做（10 轮 p50/p95、上行字节、真实厨房噪声/内置麦打断待测）。
- **P1-4 `model_contrib`**：已闭环（逐轮记录 vision/prefilter/local_cv/audio 贡献）。
- **P1-5 冷启动三阶段时延**：仍未做（3 次冷启动中位/最大、ASR 异步加载评估）。

### 终评牌面变化

- **W2** 从「缺数字」升为「有历史可复算统计 + 明确真实厨房边界」；最高性价比剩余动作仍是真实厨房 6 场景×≥10 帧标签化评测。
- **W6** 从「无守护/无长稳」升为「看门狗 3.523s 实测 + soak 工具 + 真实 OOM 发现并修复」；24h 满时长与内置麦声学复测仍待补，不提前宣称通过。
- **F5** 真板实拍成片仍是唯一投稿硬缺口（当前仅 170.02s 分镜草稿 `video/zaoling_demo_animatic_draft.mp4`）。
