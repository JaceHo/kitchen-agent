# 灶灵 ZaoLing · 投稿淘汰阶段复审与提交就绪总表（2026-12-23）

> 对象：`/Users/jace/code/zaoling`（品牌 **灶灵 ZaoLing**；GitHub `JaceHo/kitchen-agent`，默认分支 `main`）。
> 本文件按「形式审查 → 初审硬闸 → 终评四维 → 获奖/传播」逐层复审，并给出全量材料、脚本、代码库总览。
> 边界：本文所有数字来自当前仓库实测/证据文件；未测项明确写「未测」，视频草稿明确标「分镜草稿」，不冒充真板实拍成片。

## 0. 结论先行

1. **可修项已在本轮闭环**：P0-1 切页/Omni 后台巡检与全局告警；P0-2 预筛 `max_reuse_sec=60` 到期强制重判；P0-3 对外口径/指标/评审包刷新；P1-4 巡检报告 `model_contrib`；GitHub 已设为 public 且最新 `main` 已推送（匿名 HTTP 200）；170s 分镜草稿视频已生成并入库。
2. **当前质量门禁**：全量 pytest **1916 收集 / 1863 passed / 53 skipped**；`scripts/claims_lint.py` **PASS（19 文件，0 违规）**；`scripts/coverage_report.py` **163 道菜谱、常见食材池 82/82、演示高频 20/20**；`scripts/review_packet.py` **PASS，PENDING=1**。
3. **唯一还卡投稿硬闸的缺口**：**真板实拍成片视频**（≤3 分钟，必须含板端实拍画面与判定的动作落地）。仓库现有 `video/zaoling_demo_animatic_draft.mp4` 是带标注的 **170s 分镜草稿**，替换真拍镜头后即可转成片。
4. **终评主要升级点**：真实厨房动态评测与 unknown 率、真机内置麦声学打断复测/诚实边界、24h 长稳与看门狗、真实双灶三态证据；这些是「从能过初审到能拿奖」的差距，不是功能数量问题。

---

## 1. 淘汰阶段复审（形式 → 初审 F1–F6 → 终评 W1–W6 → 获奖/传播）

### 1.1 形式审查 / 资格闸

| 检查项 | 状态 | 证据 | 淘汰风险 | 下一步 |
|---|---|---|---|---|
| 仓库可公开访问 | ✅ PASS | `https://github.com/JaceHo/kitchen-agent` 匿名 200；`visibility=PUBLIC`；`main` 已同步 | 低 | 保持提交前再验一次 |
| 许可证 | ✅ PASS | `LICENSE`（MIT），已入库 | 低 | 无 |
| 硬规格：视频 ≤3 分钟 | ⚠️ 草稿满足 | `video/zaoling_demo_animatic_draft.mp4` 170.02s（草稿，非真拍成片） | **高：草稿不能当终稿提交** | 补真拍镜头转成片 |
| 截止时间 | ⏳ 待执行 | 作品提交问卷截止 **2027-01-15**；初审 2 个工作日反馈（`docs/SUBMISSION.md`） | 中：流程性淘汰 | 提前 3–5 天提交，留回执 |
| 敏感信息 | ✅ PASS | 已扫描 tracked 代码/数据：未发现密钥、私钥、`.env`、凭证文件；`.gitignore` 排除本地配置/事件日志 | 低 | 提交前再跑一次扫描 |
| 口径一致 | ✅ PASS | `claims_lint.py` 19 文件 0 违规；隐私口径写明「推理帧经 MAP、出网仅结构化事件、非连续录像」 | 低 | 每次改文档后重跑 |

### 1.2 初审硬闸（2 个工作日定生死，F1–F6）

| 编号 | 审核官会怎么杀 | 我们当前状态 | 现值证据 | 风险 | 闭环动作 |
|---|---|---|---|---|---|
| F1 动作←判定 | 只有聊天/预装 demo 换皮，模型判定不驱动动作 | ✅ PASS | `kitchen/replay.py` 可回放 score→tier→planned/executed；`scripts/golden_path_demo.py` 9 事件链全绿；`tests/test_competition_ready.py` 锁死；动作链 语音喊话/推送/屏幕告警/事件 | 低 | 视频第一幕直接给「判定→动作」 |
| F2 硬件真参与 | 全程 Mac 录屏，板子只当屏幕/喇叭 | ✅ PASS | `data/board_evidence.json`、`data/map_latency.json`、`data/board_p0_p1_evidence.json` 均 `hostkind=board`（`maixcam2-943c`）；板端 MAP 3/3 p50 1.29s/max 1.62s；真板省电/报警/相机证据 | 低 | 成片保留「板端实拍 + 板端画面」 |
| F3 场景具体可验证 | 万能助手，没有黄金链路/成功判据 | ✅ PASS | 主链「离开厨房 + 灶热 + 无人 → warn 30s → danger → 喊话/推送」；第二幕「盘点→推荐→拿菜→分步/计时」；`docs/DEMO-SCRIPT.md` 170s 分镜 | 低 | 视频按黄金链路收束，不堆功能 |
| F4 过程可复现 | 仓库私有/缺件/数字无分母 | ✅ PASS | 仓库 public；README 一键命令；`data/metrics.json` + `docs/METRICS.md`；`review_packet.py`；全量 pytest 1916 收集/1863 passed/53 skipped | 低 | 提交前跑 `review_packet.py --strict`（视频补齐后清零） |
| F5 流程规格 | 入口弄错/视频超时/非真实场景/拖到最后一刻 | ⚠️ PARTIAL | 清单与截止已写；分镜草稿 170s 已出；**真板实拍成片未补** | **高（当前最大）** | 按 `video/SHOTLIST.md` 补拍 01/02/04/05/06/07/08/03 镜头，重跑 `make_demo_animatic.py` 导出非 draft 成片 |
| F6 真实性与合规 | 合成冒充真实、隐私/版权/口径自相矛盾 | ✅ PASS（有护栏） | 草稿每页标「ANIMATIC DRAFT/待补真拍」；真板证据独立；隐私精确口径由 claims_lint 守卫；手机远程确认明确「规划中」；真机内置麦打断明确「待复测」 | 中：草稿误交 | 成片保留口径；不把草稿命名/提交成最终片 |

**初审结论**：F1/F2/F3/F4/F6 已成硬证据；**F5 是真板实拍成片**。一旦补拍完成并跑 `review_packet.py --strict` 清零，初审硬闸具备提交条件。

### 1.3 终评胜负手（W1–W6，零和四维）

| 编号 | 胜负手 | 当前状态 | 证据/数字 | 主要风险 | 升级 / 赢点建议 |
|---|---|---|---|---|---|
| W1 机制主张 | 一句可复述、别家没有的机制 | ✅ 强 | 三层护栏：① 决策时序（盘点→推荐→拿菜）② 双模式时序状态机（离画框≠离开厨房，30/60s 宽限，人在场优先）③ SHA-256 哈希证据链 | 首屏若只说「厨房安全摄像头」会被同质化 | 首屏/首句固定讲「一块板，两个专家」+「离画框 ≠ 离开厨房」；视频前 5 秒给机制钩子 |
| W2 数字与失败路径 | 可复算数字、条件、失败降级 | 🟡 中强 | 板端 MAP 3/3 p50 1.29s/max 1.62s；静态预筛 12→5（58.3%）/12→3（75.0%）；断网→unknown 不假报 safe；163 菜谱/82 覆盖；1916 收集/1863 passed | 真实动态帧跳过率、unknown 率、小时费用**未测**；评委可能追问 | 48h 内做 6 场景×≥10 帧动态评测；把「失败路径」在视频中保留 5–8s |
| W3 模型相关性 | MiniCPM 是承重墙，不是贴牌 | ✅ 强 | VLM（MiniCPM-V 4.7-1B）做视觉语义；Omni（MiniCPM-o 4.5）做实时问答；SenseVoice ASR；YOLO11 Pose 本地旁证；`model_contrib` 逐轮记录视觉/预筛/本地旁证/音频接口贡献 | 菜谱确定性检索可能被误读「不用模型」 | 视频明确讲「模型做看/听/问，确定性工程做菜谱与兜底」；保留本地 VLM 漂移如实记录 |
| W4 传播价值 | 故事、画面、记忆点 | 🟡 中 | 170s 分镜草稿（真板界面+真实管理台/手机截图+合成配音）；「省 15–25 元/顿」「每日语音简报」 | 草稿无真人/真板实拍，传播力弱 | 补 6–8 个真拍镜头（尤其板端三目标、danger 喊话、设备旁确认、做菜步骤）；开头 5 秒加真实厨房钩子 |
| W5 文档-代码-演示一致 | 数字/日志/视频能互相对上 | ✅ 强 | `claims_lint` PASS；事件哈希链；`review_packet.py` 自动汇总；EVAL 诚实边界；草稿标注清楚 | 终稿剪辑后忘了重跑口径/证据包 | 成片导出后按 `SHOTLIST` 更新 `docs/REVIEW-PACKET.md`、`docs/METRICS.md`，再跑 strict |
| W6 完整度/成熟度 | 真正常驻，不掉链子 | 🟡 中 | 后台巡检已解耦（烹饪/Omni/复盘页不停摆）；Omni 语音告警暂存补播；基础省电真板实测（背光 49.47→24.21→0、预览 4.66→1.06fps） | 24h 长稳/看门狗/真机内置麦声学打断/手机远程确认未完成 | 优先补 24h soak + watchdog；播报/告警冲突边界；手机远程确认保持「规划中」不吹 |
| 获奖/传播 | 从过初审到拿主奖/社区资源 | 🟡 有上升空间 | 机制+双技能+真板+哈希链+诚实边界已具备；S1 获奖画像偏「真实故事+硬数字」 | 故事还停留在功能层，缺真实家庭一餐/一次告警的完整叙事 | 用真实厨房拍一条「离开厨房→预警→回来继续做饭」的 45–60s 故事版；配 170s 完整版一并提交/传播 |

---

## 2. 全量总表：aspects / status / todos / time-cost / 升级与获奖点

> 工时按已有代码/素材估算；**新增直接现金成本≈0**（已有松果 CAM、USB 麦、开源工具/本机 ffmpeg；MAP token 按实际用量计费，当前未计量）。  
> 时间单位：人时（h）或工作日（d）。

| # | 方面（Aspect） | 当前状态（Status） | 剩余 Todo | 时间/成本 | 升级/获奖点建议 |
|---|---|---|---|---|---|
| 1 | 品牌与定位（灶灵 ZaoLing / 灶台哨兵 / 灶台私厨） | ✅ 已统一（README/PITCH/UI/文档）；保留 launcher app id `kitchen_agent`、包名 `kitchen` 兼容契约 | 无 | 0 | 首屏一句「一块板，两个专家」；答辩不展开内部旧名 |
| 2 | 安全核心：同帧三目标 + 双模式状态机 + unknown | ✅ 已实现并测试 | 动态评测补真实双灶三态；保留 unknown 失败样本视频 | 4–8h + 真实厨房时段 | W1/W2 核心：讲「离画框≠离开厨房」与「看不清报 unknown 转人工」 |
| 3 | 切页/Omni 后台巡检 + 全局告警（P0-1） | ✅ 本轮已修：烹饪/复盘/Omni 后台巡检；复用主线程帧；全局告警条；Omni 语音告警暂存补播 | 真板 10 分钟冒烟留日志/视频；可加板端实拍 | 1h（真板冒烟）| 差异化：「做菜/问 AI 时安全也不下线」，直接对应 W1/W6 |
| 4 | 预筛节流 `max_reuse_sec=60` | ✅ 已实现：静止复用、到期强制重判、记录 `forced_reason=max_age` | 动态帧跳过率/节省调用统计 | 2–3h（评测）；0 现金 | W2 数字：「不重复烧模型」+ 真实节省比例；诚实注明静态小样本 |
| 5 | Omni 实时问答与语音打断 | 🟡 部分：顺序多轮通过；QA USB 输入路径 3 轮通过；真机内置麦声学打断待复测；AEC 抑制 2–5dB | 重测内置麦/外放声学路径；录 QA USB 近端有效镜头；双工声学不过就写边界 | 2–4h + USB 麦/厨房环境 | W3：MiniCPM-o 官方模型亮点；通过即大加分，未通过按现有边界讲，绝不夸大 |
| 6 | 灶台私厨（163 菜谱 / 82 覆盖 / 三源食材池 / 手机补图） | ✅ 已实现；163 道菜谱、常见池 82/82、高频 20/20 | 拍真实台面→食材池确认→推荐→步骤卡/计时；手机补图真实镜头 | 1–2h（录制） | W1 时序护栏（推荐先于拿菜）+ W4 省 15–25 元/顿故事 |
| 7 | 家庭饮食记忆与营养粗估 | ✅ dev 已验证；真板营养条有截图；边界清楚（±30%、非医疗） | 真板审计页饮食筛选可补一张截图；真实称重对照未测（不强求） | 1h | W6 产品化亮点：家庭常驻记忆；继续守住非医疗边界 |
| 8 | 管理台 + `/capture` 手机站（8770） | ✅ 已实现：统一站/六 Tab/手机补拍/只读历史/导出/163 菜谱可点开 | 手机远程确认「我在这里」= 规划中；若做需 1–2d 且补链路/安全测试 | 0 或 1–2d（可选） | 不改核心也能讲「设备在场零手机，不在场手机补位」；手机远程确认未实现前不宣称 |
| 9 | 通知升级链（飞书默认/Server酱/WxPusher） | ✅ 已实现单向推送；管理台测试消息 | 录一段真实 danger 推送到达画面；管理台配置页截图已有 | 0.5h | W5：判定→语音→推送→事件链闭环在同一时间轴出现 |
| 10 | 闲时省电 / 快速唤醒 | ✅ 真板实测：背光 49.47→24.21→0；触摸/语音唤醒 156ms/267ms；预览 4.66→1.06fps；CPU 32.94%→20.03% | 24h 长稳/功耗计未测；`--idle-sleep-audio` 真机未测 | 12h 过夜 + 1h | W6：讲「省电不省安全」；不要写瓦数，标测试条件 |
| 11 | 真实厨房动态评测（双灶三态/unknown 率） | ⚠️ 部分：静态小样本/断网/单轮有数据；动态帧跳过率与 unknown 率未测 | 6 个场景 × ≥10 帧（开火/关火/蒸汽/人进出/遮挡/断网），出可复算 JSON | 4–8h + 厨房时段；0 现金 | **W2 最高性价比升级**：把「未测」变「小样本统计+条件」 |
| 12 | 长稳/看门狗/异常自恢复 | ⚠️ 缺 24h 证据；当前有单测/降级逻辑 | 加/验看门狗与退避；跑 24h soak（重启/断网/内存/日志轮转） | 4–8h + 过夜 | W6 成熟度：评委问「会不会跑两天挂掉」时拿日志说话 |
| 13 | 模型贡献可查 `model_contrib` | ✅ 本轮已加：视觉调用/预筛复用/到期重判/本地 CV 旁证/音频接口状态 | 视频/答辩引用该字段；补一份真实巡检事件例子 | 0.5h | W3 防「贴牌」质疑：哪个模型做了哪一步，逐轮可查 |
| 14 | 视频 / 传播素材 | 🟡 分镜草稿已出（170.02s，9 段，合成配音，明确标 draft）；真拍成片缺 | 按 `video/SHOTLIST.md` 补 01/02/03/04/05/06/07/08 真拍镜头；重跑脚本导出非 draft 成片 | 拍摄 2–4h + 剪辑/重渲 1–2h；0 现金 | **当前第一优先级（F5/W4）**：真板实拍+真实厨房故事，前 5 秒钩子 |
| 15 | 文档与口径（README/PITCH/EVAL/METRICS/评审包） | ✅ 已刷新；claims_lint PASS；review_packet 仅剩成片 PENDING | 成片完成后把 SHOTLIST/视频名/评测数字同步进 SUBMISSION/REVIEW-PACKET | 0.5–1h | W5：保持「数字—证据—视频」一一对应，避免自相矛盾 |
| 16 | GitHub / 许可 / 可复现 | ✅ 已 public（HTTP 200）、MIT、main 已推送、脚本/素材入库 | 提交前再跑一次敏感扫描 + strict | 15min | F4 直接得分：审核可匿名复跑 |
| 17 | 投稿流程（问卷/回执/截止） | ⏳ 待提交 | 填作品问卷、存回执、盯 2 工作日初审反馈；最晚 2027-01-15 | 1h | 设 2027-01-10 内部截止，避免流程淘汰 |
| 18 | 撞车终扫 | ⏳ 计划 2027-01-09～12 | 按 `docs/COMPETITION.md` 做 GitHub/B站/小红书/Discord 扫描并留痕 | 2h | 附 10 行《撞车对照表》强化差异化 |

**成本小结**：新增硬件/软件现金≈0；总剩余工时约 **2–4 个工作日**可清零投稿硬缺口（其中真拍成片 3–6h、动态评测 4–8h、24h soak 过夜）；MAP token 费用未计量，不编造。

---

## 3. 文档/材料总览

| 材料 | 作用 | 状态 | Todo / 时间 | 升级建议 |
|---|---|---|---|---|
| `README.md` | 总入口、架构、快速开始、口径 | ✅ 已刷新（公开仓库、后台巡检、模型分工） | 成片后补最终视频链接 | 保持第一屏「一块板，两个专家」 |
| `docs/PITCH.md` | 申报文案/隐私精确口径 | ✅ 已刷新；claims_lint PASS | 无 | 问卷/视频字幕沿用 §0.1 口径 |
| `docs/PROJECT.md` | 项目说明与版本演进 | ✅ 已刷新 | 无 | 答辩补充真实用户故事 |
| `docs/EVAL.md` | 实测数字与诚实边界 | ✅ 诚实分列；部分未测项已列明 | 补动态评测/24h 后回填 4–6h | 把「未测」变「有条件小样本」 |
| `docs/METRICS.md` | 可复算硬数字真源 | ✅ 1916 收集/163 菜谱/82 覆盖 | metrics_report 自动生成 | 不手改数字 |
| `docs/SUBMISSION.md` | 投稿对照/清单 | ✅ 已更新（公开、分镜草稿） | 成片后更新最终文件名/链接 15min | 加「提交前 72h 清单」勾选 |
| `docs/SUBMISSION-CHEATSHEET.md` | 一页速查/评审口径 | ✅ 已刷新 | 成片后加 3 行实拍时间码 15min | 评审 5 分钟能看完 |
| `docs/DEMO-SCRIPT.md` | 170s 分镜与拍摄约束 | ✅ 与视频草稿一致 | 补真拍镜头按此拍 2–4h | 前 5 秒加真实钩子 |
| `docs/REVIEW-PACKET.md` | 评审证据包（自动生成） | ✅ PASS，PENDING=1（成片） | 成片后重跑清零 5min | 提交前跑 `--strict` |
| `docs/USE-CASE-MATRIX.md` | 场景/边界矩阵 | ✅ 已刷新 | 无 | 答辩防「万能助手」质疑 |
| `docs/MODEL-CONTRIBUTION.md` | 模型贡献说明 | ✅ | 补 `model_contrib` 示例 30min | W3 直接引用 |
| `docs/LOCAL-MODEL.md` | 本地 MiniCPM 链路/边界 | ✅ | 无 | 讲清 LAN 本地 vs MAP 默认 |
| `docs/ENVIRONMENTS.md` | dev/qa/板端环境与声学边界 | ✅ | 无 | 评委复现入口 |
| `docs/S2-EDGE-SOTA-AUDIT-2026-12-22.md` | 审计历史快照+复审注记 | ✅ 已补注 P0-1/P1-4 闭环 | 无 | 作为「知错能改」证据 |
| `docs/SUBMISSION-READINESS-2026-12-23.md` | 本文件：淘汰阶段复审+总表 | ✅ 已生成 | 每次阶段推进时更新 | 内部作战表 |
| `video/zaoling_demo_animatic_draft.mp4` | 170.02s 分镜草稿 | ✅ 已生成并入库 | 替换真拍镜头 3–6h | F5/W4 当前第一优先 |
| `video/storyboard_contact_sheet.png` | 9 格分镜总览 | ✅ | 无 | 传播/答辩一页图 |
| `video/SHOTLIST.md` / `video/shots/README.md` | 分镜表与补拍替换说明 | ✅ | 按编号放真拍镜头 | 指定镜头清单，降低补拍成本 |
| `assets/demo/*.png` | 视频草稿用真实界面截图（板端/管理台/手机/审计） | ✅ 已入库 | 真拍后可保留作叠画 | 不依赖本机 scratch 路径 |
| `data/*.json` + `data/*.jsonl` | 真板延迟/离线/预筛/省电/审计证据 | ✅ 已入库（敏感日志已忽略） | 动态评测新增 JSON 4–8h | 证据编号与视频时间码对应 |

---

## 4. 脚本总览

| 脚本 | 作用 | 状态 | Todo / 时间 | 升级/获奖建议 |
|---|---|---|---|---|
| `scripts/claims_lint.py` | 对外口径禁词/必含句/菜谱数字守卫 | ✅ PASS（19 文件） | 每次改文档后跑 1min | 交稿前最后一跑并贴结果 |
| `scripts/metrics_report.py` | 单文件生成 `data/metrics.json` + `docs/METRICS.md`（测试/菜谱/覆盖） | ✅ 本轮修复 PATH pytest + 生成文件忽略脏检查 | 无 | W2 可复算真源 |
| `scripts/coverage_report.py` | 菜谱食材覆盖与高频菜可复算 | ✅ 163/82/82/20/20 | 无 | 答辩直接跑 |
| `scripts/review_packet.py` | 评审证据包/测试收集/链校验/PENDING | ✅ 已更新分镜草稿识别；PASS PENDING=1 | 成片后跑 `--strict` 5min | 提交闸门 |
| `scripts/board_preflight.py` | 板端一条命令采集 hostkind=board 证据 | ✅ 已有板端结果 | 成片前可复跑 10min | F2 硬证据 |
| `scripts/board_run.py` (+ `kitchen/board_ui.py`) | 真板主运行：UI/巡检/Omni/语音/省电 | ✅ 后台巡检已支持 | 真板冒烟+录屏 1h | F2/W1 演示主入口 |
| `scripts/deploy_zaoling.sh` / `deploy_qa.sh` | 部署到 `/maixapp/zaoling` | ✅ 已有脚本 | 若重刷板需 15min | 评委可复现部署 |
| `scripts/make_demo_animatic.py` | 生成 170s 分镜草稿；支持 `video/shots/NN.mp4|png` 替换重渲 | ✅ 本轮新增 | 用户补镜头后重跑 1–2h | W4 快速迭代成片 |
| `scripts/qa_usb_capture.py` | QA USB 输入路径声学验证 | ✅ 本轮入库 | 重做 3 轮近端演示 30min | 支撑「QA USB 通过、内置麦待复测」口径 |
| `scripts/golden_path_demo.py` / `journey_demo.py` | 黄金路径回放演示 | ✅ 9 事件链 | 无 | F1 机制主张证据 |
| `scripts/board_power_bench.py` | 真板省电/唤醒 bench | ✅ 有 `board_power_test.json` | 24h soak 另做 4–8h+过夜 | W6 产品化 |
| `scripts/lan_local_vlm.py` / `dev_setup.sh` / `verify_env.py` | 本地 VLM/开发环境/自检 | ✅ | 无 | 复现入口 |
| `scripts/audio_setup.py` / `dev_audio_loop.py` / `voice_dev.sh` | 本地音频/Omni 回放联调 | ✅ | 无 | 声学边界复现 |

---

## 5. 代码库模块总览

| 模块/目录 | 作用 | 状态 | Todo / 时间 | 升级/获奖点 |
|---|---|---|---|---|
| `kitchen/board_ui.py` | 640×480 触屏 UI、主循环、巡检调度、Omni/语音、全局告警、省电 | ✅ P0-1 本轮修复并测 | 真板冒烟 1h | 「切页不脱岗」直接可演示 |
| `kitchen/patrol.py` | 同帧多目标调度、预筛、本地旁证、报告、`model_contrib` | ✅ 本轮补贡献记录 | 动态评测 4–8h | W2/W3 数据出口 |
| `kitchen/state.py` | 双模式时序状态机、宽限、降级、unknown | ✅ | 真实双灶三态样本 2–4h | W1 机制核心 |
| `kitchen/perception.py` / `vision.py` | MiniCPM-V 视觉判定/JSON 约束/本地 VLM 兼容 | ✅ | 无 | W3 承重墙 |
| `kitchen/prefilter.py` | 16×16 帧差预筛、60s 到期强制重判 | ✅ 本轮已修+测 | 动态跳过率 2h | W2 降本数字 |
| `kitchen/omni_realtime.py` / `omni_aec.py` | MiniCPM-o 实时问答、AEC/低延迟音频、打断重放 | ✅ 顺序多轮/USB 路径通过；内置麦待复测 | 2–4h 重测 | W3 语音亮点 |
| `kitchen/audio.py` / `voice_flow.py` | SenseVoice 口令/提示音/音频事件接口 | ✅ 接口与单测；板端音频分类器未接生产 | 接分类器 1–2d（可选） | 多模态旁证 roadmap，勿写成已落地 |
| `kitchen/recipes.json` / `cooking.py` / `ingredient_pool.py` | 163 道菜谱确定性检索、做菜会话、三源食材池 | ✅ 82/82 覆盖 | 真拍做菜流程 1–2h | W1 决策时序 + W4 故事 |
| `kitchen/nutrition_memory.py` | 饮食日志/营养粗估/家庭档案/哈希链 | ✅ dev 验证 | 真板审计页补图 1h | W6 家庭记忆 |
| `kitchen/harness.py` + `relation_index.py` | 统一上下文/经验记忆/动作视图/同类换菜 | ✅ | 无 | 工程完整度 |
| `kitchen/console.py` / `photo_inbox.py` / `notifier.py` / `audit.py` | 8770 管理台+手机补拍、飞书等通知、哈希事件链 | ✅ | 真实推送/手机页镜头 0.5h | W5 过程可查 |
| `kitchen/replay.py` | 无板回放判定→动作→事件链 | ✅ | 视频中可用 5s 展示 | F1 防「套壳」证据 |
| `board_app/` + `assets/brand/` + `assets/demo/` | 板端 launcher/icon/品牌/视频素材 | ✅ | 无 | 品牌统一 |
| `tests/` | 1916 收集 / 1863 passed / 53 skipped（含真机硬件用例 skip） | ✅ 全绿 | 新增动态评测脚本时补测 | 可复算工程成熟度 |
| `data/` | 真板延迟/预筛/离线/省电/运行时/证据 JSON | ✅ | 动态评测结果 JSON | 证据链可复核 |

---

## 6. 下一步执行顺序（按淘汰阶段收益排序）

### P0 · 今天/4–6h：清零唯一硬缺口（真板实拍成片）

1. 按 `video/SHOTLIST.md` 补拍镜头，放入 `video/shots/`：
   - `01.mp4`：厨房台面/真板，用户说「我出门了」（8–12s）
   - `02.mp4`：真板同帧三目标逐条判定（15–25s）
   - `03.mp4`：设备语音主动汇报「今天厨房一切正常」（6–10s）
   - `04.mp4`：危险反例（`away + 灶热 + 无人 → summon/danger → 语音+推送`；安全拍摄：不要真的无人看管明火，可用电磁炉/热水蒸汽/安全受控场景并如实标注）
   - `05.mp4`：设备旁语音/触屏确认「我在这里」（8–12s；不要拍未实现的手机远程确认）
   - `06.mp4`：Omni 边做边问（只拍已验证的顺序多轮或 QA USB 近端路径；内置麦打断不写成已通过）
   - `07.mp4`：做菜主流程：拍台面/手机补图→食材池确认→推荐→步骤卡+计时（15–25s）
   - `08.mp4`：管理台/手机看事件 + 哈希链（8–12s）
2. 重跑：
   ```bash
   /opt/homebrew/opt/python@3.12/bin/python3.12 scripts/make_demo_animatic.py
   ```
   产出替换后的草稿/成片；把非 draft 成片命名为 `video/zaoling_demo_final.mp4`（当前脚本输出固定为 draft 名，可在成片后复制/改名，或后续让我改导出名）。
3. 同步文档并清闸：
   ```bash
   /opt/homebrew/opt/python@3.12/bin/python3.12 scripts/metrics_report.py
   /opt/homebrew/opt/python@3.12/bin/python3.12 scripts/claims_lint.py
   /opt/homebrew/opt/python@3.12/bin/python3.12 scripts/review_packet.py --strict
   ```
   目标：`PENDING=0`。

### P1 · 1–2 天：把终评分数往上抬

- **动态评测（4–8h）**：自家厨房 6 场景 × ≥10 帧，补 `EVAL.md` 的 dynamic skip/unknown 率；同步 `REVIEW-PACKET`。
- **声学打断复测（2–4h）**：重测真机内置麦/外放；通过就升级口径与镜头，不通过就保留「QA USB 3 轮通过 + 内置麦待复测」。
- **24h 长稳 + 看门狗（4–8h + 过夜）**：断网/重启/内存/日志轮转；把结果写进 `EVAL.md` 与视频结尾 3 秒。
- **真实厨房故事版（2–3h）**：从 170s 版剪 45–60s 传播版，前 5 秒给钩子（「我家厨房请了个灶灵」→ 真板画面 → 告警 → 回到做菜）。

### P2 · 截止前：流程与差异化

- 填作品提交问卷并保存回执（1h；截止 2027-01-15，建议 1 月 10 日前交）。
- 2027-01-09～12 做撞车终扫并附 10 行差异表（2h）。
- 手机远程确认继续标「规划中」；若要做，预留 1–2 天且补链路/权限/安全测试后再改口径。

---

## 7. 复现命令

```bash
cd ~/code/zaoling
/opt/homebrew/bin/pytest -q tests/                     # 1916 收集 / 1863 passed / 53 skipped
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/claims_lint.py
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/metrics_report.py
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/coverage_report.py
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/review_packet.py
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/make_demo_animatic.py
```