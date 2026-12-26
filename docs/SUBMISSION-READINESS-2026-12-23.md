# 灶灵 ZaoLing · 投稿淘汰阶段复审与提交就绪总表（2026-12-23 复审更新）

> 对象：`/Users/jace/code/zaoling`（品牌 **灶灵 ZaoLing**；GitHub `JaceHo/zaoling`（原 `kitchen-agent`），默认分支 `main`，公开仓库）。
> 本文件按「形式审查 → 初审 F1–F6 → 终评 W1–W6 → 获奖/传播」逐层复审，并给出全量材料、脚本、代码库总览。
> 边界：数字来自当前仓库实测/证据文件；未测项明确写「未测/进行中」，视频草稿明确标「分镜草稿」，不冒充真板实拍成片。

## 0. 结论先行（2026-12-23 晚更新）

1. **本轮新增闭环（可复算证据已落盘）**
   - **W2 历史审计/动态帧差+unknown 率**：新增 `scripts/board_dynamic_eval.py`，落盘 `data/board_dynamic_eval.json`：板端历史 **857 条记录 / 822 轮巡检 / 45.3h**（含 1 段约 21.1h 停机）；巡检 **unknown 34/822 = 3.53%**；目标 **unknown 90/2447 = 3.68%**；预筛 **19 会话 / 2277 次目标 / 省 94.3%**；历史相邻照片帧差 **797 对，动态 ≥6 占 5.1%**（p50 0.309 / p95 6.034 / max 91.02）。**边界：历史场景以办公桌/工作台为主，不能冒充真实厨房 6 场景动态评测。**
   - **W6 看门狗 + kill -9 自恢复**：新增 `scripts/board_watchdog.py` + systemd `zaoling-watchdog.service`（interval 5s / dead-threshold 1 / 退避 5–60s / 清理死 PID busy 锁 / launcher inactive 维护态跳过）；真板受控 `kill -9` 实测 **3.523s 恢复（≤10s 通过）**，`data/board_watchdog_restart_test.json`；关键修复是先写 `/tmp/run_app.txt` 再 `systemctl restart launcher`（`method=run_app_restart_launcher`，`restarts=1 / failures=0`）。
   - **W6 soak 发现并修复真实 OOM 问题**：`scripts/board_soak.py` 在板端采集中发现 `/api/dashboard` 每次刷新重哈希全部 800+ 历史照片，导致 447MB 板端管理台线程堆积、CPU 5min37s、anon-rss ~140MB 后被 OOM killer 杀掉（`data/board_soak_pre_console_fix.json`：206.68s / 15 样本 / console 失败 14 / 可用内存最低 9.4MB；`data/board_soak_24h_pre_console_fix.json`：466.79s / 10 样本 / stale=1 / console 失败 10 / 内存最低 9.1MB）。已修：看板只验最近 12 条照片 + 照片哈希按 `(path,size,mtime,declared_sha)` 缓存 + soak 内存下限按 447MB 板带相机基线调为 50MB、console 超时 5s；修复后板端 `/api/dashboard` 3 次实测 **1.66 / 1.50 / 1.37s**（修复前 >10s 超时），链校验 872 条 ok。
   - **W6 post-fix soak 基线**：`data/board_soak.json` 26 样本 / 294.14s（<300s 标 `SMOKE`）console **0 失败**、延迟 p50 1652.6ms / max 2903.3ms、可用内存 min 81.7MB、App RSS 93.9–96.7MB、restarts 0、stale 0、温度最高 46.35°C；`data/board_soak_24h_inprogress.json` 321.23s / 11 样本 `PASS` 检查点、console 0 失败、内存 min 80.2MB、restarts 0。板端 24h soak（86400s / interval 30s）**仍在运行，未满 24h，不写成已通过**。
   - **MAP 上游抖动**：采集中观察到 2 轮 MAP `/chat/completions` 超时 → `unknown + TimeoutError`（`vlm_calls=1`、失败原因入审计），随后恢复并继续产出 safe 轮次；快速失败上限已收紧为板端 `KITCHEN_VLM_TIMEOUT=15 / KITCHEN_VLM_RETRIES=0`，避免旧 120s×2×3 目标阻塞约 12min。
2. **质量门禁**：全量 pytest / `claims_lint.py` / `metrics_report.py` / `coverage_report.py` / `review_packet.py` 需在本轮改动后重跑；结果见 §0.1。
3. **仍卡投稿硬闸的缺口**：**真板实拍成片视频（F5）**；当前 `video/zaoling_demo_animatic_draft.mp4` 是 170.02s 带标注分镜草稿，不能当终稿。
4. **仍需现场补的终评证据**：真实厨房 6 场景×≥10 帧标签化动态评测（当前仅历史办公桌审计 + 静态厨房小样本）；24h soak 满时长结果；真机内置麦/外放声学打断复测；手机远程确认保持「规划中」。

### 0.1 本轮质量门禁（提交前复核）

| 门禁 | 结果 | 说明 |
|---|---|---|
| 全量 pytest | **1927 例：1874 passed / 53 skipped** | 本轮新增看门狗/soak/动态评测/照片缓存相关单测；`tests/test_board_soak_watchdog_dynamic.py` 10+1=11 passed |
| `scripts/claims_lint.py` | 见复跑结果 | 改文档后必须重跑；旧测试数/绝对化口径禁词守门 |
| `scripts/metrics_report.py` | 见 `docs/METRICS.md` | 自动生成测试/菜谱/覆盖/预筛/省电等硬数字真源 |
| `scripts/coverage_report.py` | 163 菜谱 / 82/82 池 / 20/20 高频 | 本轮未改菜谱库 |
| `scripts/review_packet.py` | PASS，PENDING=1（成片） | 非 strict 结果；成片后跑 `--strict` 归零 |

---

## 1. 淘汰阶段复审（形式 → 初审 F1–F6 → 终评 W1–W6 → 获奖/传播）

### 1.1 形式审查 / 资格闸

| 检查项 | 状态 | 证据 | 淘汰风险 | 下一步 |
|---|---|---|---|---|
| 仓库可公开访问 | ✅ PASS | `https://github.com/JaceHo/zaoling` 公开；`main` 推送后匿名复核 | 低 | 提交前再验匿名 HTTP 200 |
| 许可证 | ✅ PASS | `LICENSE`（MIT） | 低 | 无 |
| 硬规格：视频 ≤3 分钟 | ⚠️ 草稿满足 | `video/zaoling_demo_animatic_draft.mp4` 170.02s（草稿，非真拍成片） | **高：草稿不能当终稿提交** | 补真拍镜头转成片 |
| 截止时间 | ⏳ 待执行 | 提交问卷截止 **2027-01-15**；初审 2 工作日反馈 | 中：流程性淘汰 | 建议 2027-01-10 前提交并留回执 |
| 敏感信息 | ✅ PASS | tracked 文件未见密钥/私钥/`.env`；板端 audit 照片与 `audit.jsonl` 不入公开仓；部署/凭据文件排除 | 低 | 提交前再跑一次扫描 |
| 口径一致 | ✅ 待复跑确认 | `claims_lint.py` 守门；EVAL/READINESS 已明确 W2/W6 边界与 pre-fix/post-fix 数据 | 低 | 改完本文后重跑 claims_lint |

### 1.2 初审硬闸（2 个工作日定生死，F1–F6）

| 编号 | 审核官会怎么杀 | 当前状态 | 现值证据 | 风险 | 闭环动作 |
|---|---|---|---|---|---|
| F1 动作←判定 | 只有聊天/预装 demo 换皮，模型判定不驱动动作 | ✅ PASS | `kitchen/replay.py` 回放 score→tier→planned/executed；`scripts/golden_path_demo.py` 9 事件链；`tests/test_competition_ready.py` 锁死；语音喊话/推送/屏幕告警/事件 | 低 | 视频第一幕给「判定→动作」 |
| F2 硬件真参与 | 全程 Mac 录屏，板子只当屏幕/喇叭 | ✅ PASS | `data/board_evidence.json`、`data/map_latency.json`、`data/board_p0_p1_evidence.json` 均 `hostkind=board`；板端 MAP 3/3 p50 1.29s/max 1.62s；真板预筛/省电/离线/看门狗/soak 证据 | 低 | 成片保留板端实拍 + 板端画面 |
| F3 场景具体可验证 | 万能助手，没有黄金链路/成功判据 | ✅ PASS | 主链「离开厨房 + 灶热 + 无人 → warn 30s → danger → 喊话/推送」；第二幕「盘点→推荐→拿菜→分步/计时」；`docs/DEMO-SCRIPT.md` 170s 分镜 | 低 | 视频按黄金链路收束，不堆功能 |
| F4 过程可复现 | 仓库私有/缺件/数字无分母 | ✅ PASS | 仓库 public；README 一键命令；`data/metrics.json` + `docs/METRICS.md`；`review_packet.py`；全量 pytest 1927 例（1874 passed / 53 skipped） | 低 | 成片后跑 `review_packet.py --strict` |
| F5 流程规格 | 入口弄错/视频超时/非真实场景/拖到最后一刻 | ⚠️ PARTIAL | 分镜草稿 170s 已出；**真板实拍成片未补** | **高（当前最大）** | 按 `video/SHOTLIST.md` 补 01/02/04/05/06/07/08/03 镜头并重渲 |
| F6 真实性与合规 | 合成冒充真实、隐私/版权/口径自相矛盾 | ✅ PASS（有护栏） | 草稿每页标 ANIMATIC DRAFT；真板证据独立；隐私精确口径由 claims_lint 守卫；手机远程确认标规划中；内置麦打断标待复测；soak pre-fix 失败如实保留 | 中：草稿误交 | 成片保留口径；不把草稿命名/提交成最终片 |

**初审结论**：F1/F2/F3/F4/F6 已成硬证据；**F5 真板实拍成片**仍是唯一硬缺口。

### 1.3 终评胜负手（W1–W6，零和四维）

| 编号 | 胜负手 | 当前状态 | 证据/数字 | 主要风险 | 升级 / 赢点建议 |
|---|---|---|---|---|---|
| W1 机制主张 | 一句可复述、别家没有的机制 | ✅ 强 | 三层护栏：① 决策时序（盘点→推荐→拿菜）② 双模式时序状态机（离画框≠离开厨房，30/60s 宽限）③ SHA-256 哈希链 | 首屏只说「厨房安全摄像头」会被同质化 | 首屏固定讲「一块板，两个专家」+「离画框 ≠ 离开厨房」；前 5 秒给机制钩子 |
| W2 数字与失败路径 | 可复算数字、条件、失败降级 | 🟡 中强（已补历史统计，真实厨房动态仍缺） | 板端 MAP 3/3 p50 1.29s/max 1.62s；静态预筛 58.3%/75.0%；历史审计 822 轮/45.3h unknown 3.53%（目标 3.68%）、预筛 94.3%、帧差动态 5.1%；断网→unknown 不假报 safe；MAP 抖动→TimeoutError unknown；163 菜谱/82 覆盖；pytest 1927 | 历史场景是**办公桌**不是厨房；不能把 5.1% 当真实厨房动态率；评委追问小时费用 | 48h 内现场采真实厨房 6 场景×≥10 帧（开火/关火/蒸汽/人进出/遮挡/断网），生成标签化可复算 JSON；视频保留 5–8s 失败路径 |
| W3 模型相关性 | MiniCPM 是承重墙，不是贴牌 | ✅ 强 | VLM MiniCPM-V 4.7-1B；Omni MiniCPM-o 4.5；SenseVoice ASR；YOLO11 Pose 本地旁证；`model_contrib` 逐轮记录视觉/预筛/本地旁证/音频接口贡献；板端超时收紧 15s/0 重试 | 菜谱确定性检索可能被误读「不用模型」 | 视频明确「模型做看/听/问，确定性工程做菜谱与兜底」；保留 MAP 抖动 unknown 诚实样本 |
| W4 传播价值 | 故事、画面、记忆点 | 🟡 中 | 170s 分镜草稿（真板界面+管理台/手机截图+合成配音）；「省 15–25 元/顿」「每日语音简报」 | 草稿无真人/真板实拍，传播力弱 | 补 6–8 个真拍镜头（板端三目标、danger 喊话、设备旁确认、做菜步骤）；开头 5 秒真实厨房钩子 |
| W5 文档-代码-演示一致 | 数字/日志/视频能互相对上 | ✅ 强 | claims_lint 守门；事件哈希链；review_packet 自动汇总；EVAL 诚实边界；pre-fix/post-fix soak 证据分列；本轮代码/证据/文档同步 | 成片剪辑后忘重跑门禁 | 成片后更新 REVIEW-PACKET/METRICS/READINESS 再跑 strict |
| W6 完整度/成熟度 | 真正常驻，不掉链子 | 🟡 中强（自恢复/soak 工具/吞吐修复已补，24h 未满） | 后台巡检解耦；看门狗 kill -9 **3.523s 恢复**；soak 发现并修管理台 OOM（看板只验最近 12 照片+哈希缓存，API 1.37–1.66s；post-fix 294s SMOKE：console 0 失败、mem min 81.7MB、restarts 0、stale 0；24h 5min 快照 PASS 321s）；省电真板实测背光 49.47→24.21→0、预览 4.66→1.06fps；24h soak 运行中未满 24h | 24h 长稳未满；真机内置麦声学打断待复测；手机远程确认未做 | 让 post-fix 24h soak 跑完并落盘 JSON；补 `--idle-sleep-audio` 声学唤醒/长稳；播报/告警冲突边界；手机远程确认保持「规划中」不吹 |
| 获奖/传播 | 从过初审到拿主奖/社区资源 | 🟡 有上升空间 | 机制+双技能+真板+哈希链+诚实边界；本轮补真实 OOM 修复与失败证据 | 故事仍停在功能层，缺真实家庭一餐/一次告警完整叙事 | 剪一条 45–60s「离开厨房→预警→回来继续做饭」故事版 + 170s 完整版；答辩用 OOM→修复→复测作为 W6 成长证据 |

---

## 2. 全量总表：aspects / status / todos / time-cost / 升级与获奖点

> 工时按已有代码/素材估算；**新增直接现金成本≈0**（已有松果 CAM、USB 麦、开源工具/本机 ffmpeg；MAP token 按实际用量计费，当前未计量）。
> 时间单位：人时（h）或工作日（d）；「进行中」不写成完成。

| # | 方面（Aspect） | 当前状态（Status） | 剩余 Todo | 时间/成本 | 升级/获奖点建议 |
|---|---|---|---|---|---|
| 1 | 品牌与定位（灶灵 ZaoLing / 灶台哨兵 / 灶台私厨） | ✅ 已统一（README/PITCH/UI/文档）；保留 app id `kitchen_agent`、包名 `kitchen` 兼容契约 | 无 | 0 | 首屏一句「一块板，两个专家」；答辩不展开内部旧名 |
| 2 | 安全核心：同帧三目标 + 双模式状态机 + unknown | ✅ 已实现并测试；MAP 抖动/断网→unknown 已实测 | 真实厨房 6 场景标签化动态评测；保留 unknown 视频样本 | 4–8h + 厨房时段；0 现金 | W1/W2 核心：讲「离画框≠离开厨房」「看不清报 unknown 转人工」 |
| 3 | 切页/Omni 后台巡检 + 全局告警（P0-1） | ✅ 已修：烹饪/复盘/Omni 后台巡检；复用主线程帧；全局告警条；Omni 语音告警暂存补播 | 真板 10 分钟冒烟留日志/视频 | 1h | 「做菜/问 AI 时安全也不下线」直接对应 W1/W6 |
| 4 | 预筛节流 `max_reuse_sec=60` + 历史节省率 | ✅ 已实现并测；历史审计 19 会话/2277 次目标省 94.3%，已见 `max_reuse_cap_seen=true` | 真实厨房动态帧跳过率（历史为办公桌）；补真实厨房样本 | 2–4h；0 现金 | W2：「不重复烧模型」+真实节省比例，诚实标注办公桌边界 |
| 5 | Omni 实时问答与语音打断 | 🟡 部分：顺序多轮通过；QA USB 输入 3 轮通过；真机内置麦声学打断待复测；AEC 抑制 2–5dB | 重测内置麦/外放声学路径；录 QA USB 近端有效镜头；不过就写边界 | 2–4h + USB 麦/厨房环境 | W3：MiniCPM-o 官方模型亮点；通过加分，不通过按现有边界讲 |
| 6 | 灶台私厨（163 菜谱 / 82 覆盖 / 三源食材池 / 手机补图） | ✅ 已实现；163 道菜谱、常见池 82/82、高频 20/20 | 拍真实台面→食材池确认→推荐→步骤卡/计时；手机补图镜头 | 1–2h（录制） | W1 时序护栏（推荐先于拿菜）+ W4 省 15–25 元/顿故事 |
| 7 | 家庭饮食记忆与营养粗估 | ✅ dev 已验证；真板营养条有截图；边界清楚（±30%、非医疗） | 真板审计页饮食筛选补一张截图；真实称重对照未测（不强求） | 1h | W6 产品化亮点：家庭常驻记忆；守住非医疗边界 |
| 8 | 管理台 + `/capture` 手机站（8770） | ✅ 已实现且本轮修性能：看板只验最近 12 条照片 + 哈希缓存；板端 dashboard 1.37–1.66s（修复前 >10s/OOM）；六 Tab/补拍/导出/菜谱详情 | 手机远程确认「我在这里」= 规划中（若做需 1–2d + 链路/安全测试）；补真实推送/手机页镜头 | 0 或 1–2d（可选） | 讲「设备在场零手机，不在场手机补位」；手机远程确认未实现前不宣称 |
| 9 | 通知升级链（飞书默认/Server酱/WxPusher） | ✅ 单向推送已实现；管理台测试消息 | 录一段真实 danger 推送到达画面 | 0.5h | W5：判定→语音→推送→事件链闭环在同一时间轴 |
| 10 | 闲时省电 / 快速唤醒 | ✅ 真板实测：背光 49.47→24.21→0；触摸/语音唤醒 156ms/267ms；预览 4.66→1.06fps；CPU 32.94%→20.03% | 24h 含省电/语音唤醒长稳；`--idle-sleep-audio` 真机未测 | 过夜 + 1h | W6：「省电不省安全」；无功率计不写瓦数 |
| 11 | 真实厨房动态评测（6 场景×≥10 帧） | ⚠️ 未完成：已有历史审计 unknown/预筛/帧差（办公桌为主）+ 厨房静态小样本 + 断网轮 | 现场采 6 场景各 ≥10 帧，固定标签跑默认 VLM/预筛，出可复算 JSON | 4–8h + 厨房时段；0 现金 | **W2 最高性价比升级**：把「真实厨房动态未测」补成小样本统计+条件 |
| 12 | 长稳 / 看门狗 / 异常自恢复 | 🟡 中强：看门狗 kill -9 **3.523s**；soak 工具+OOM 修复完成；post-fix 294s SMOKE（console 0 失败、mem min 81.7MB、restarts 0、stale 0）+ 24h 321s PASS 快照；post-fix 24h soak **运行中未满 24h** | 跑满 24h soak 并更新 `data/board_soak_24h_inprogress.json`→终态；补日志轮转/内存趋势结论；保留 pre-fix OOM 证据 | 过夜；0 现金 | W6 成熟度：用「发现 OOM→修复→复测」回答「会不会挂」；不把阶段快照写成 24h 通过 |
| 13 | 模型贡献可查 `model_contrib` | ✅ 已加：视觉调用/预筛复用/到期重判/本地 CV 旁证/音频接口状态；新审计含 `vlm_calls=1` 失败轮 | 视频/答辩引用该字段；补真实巡检事件例子 | 0.5h | W3 防「贴牌」：哪个模型做了哪一步逐轮可查 |
| 14 | 视频 / 传播素材 | 🟡 分镜草稿已出（170.02s，9 段，合成配音，明确标 draft）；真拍成片缺 | 按 `video/SHOTLIST.md` 补 01/02/03/04/05/06/07/08 真拍镜头；重跑 `make_demo_animatic.py` 导出成片 | 拍摄 2–4h + 剪辑/重渲 1–2h；0 现金 | **当前第一优先级（F5/W4）**：真板实拍+真实厨房故事，前 5 秒钩子 |
| 15 | 文档与口径（README/PITCH/EVAL/METRICS/READINESS/S2） | 🟡 本轮已更新 EVAL/READINESS/S2 注记；METRICS 待重跑；claims_lint 待复跑 | 重跑 metrics/claims/review_packet；成片后同步 SHOTLIST/视频名/评测数字 | 0.5–1h | W5：「数字—证据—视频」一一对应 |
| 16 | GitHub / 许可 / 可复现 | ✅ 公开（`JaceHo/zaoling`）、MIT、脚本/素材入库；本轮新增脚本/证据待 commit/push | 提交本次改动并验匿名 raw；提交前敏感扫描 + strict | 15min | F4：审核可匿名复跑 |
| 17 | 投稿流程（问卷/回执/截止） | ⏳ 待提交 | 填作品问卷、存回执、盯 2 工作日初审反馈；最晚 2027-01-15 | 1h | 设 2027-01-10 内部截止，避免流程淘汰 |
| 18 | 撞车终扫 | ⏳ 计划 2027-01-09～12 | 按 `docs/COMPETITION.md` 做 GitHub/B站/小红书/Discord 扫描并留痕 | 2h | 附 10 行《撞车对照表》强化差异化 |

**成本小结**：新增硬件/软件现金≈0；剩余工时约 **2–4 个工作日**可清零投稿硬缺口（真拍成片 3–6h、真实厨房动态评测 4–8h、24h soak 过夜已启动）；MAP token 费用未计量，不编造。

---

## 3. 文档 / 材料总览

| 材料 | 作用 | 状态 | Todo / 时间 | 升级建议 |
|---|---|---|---|---|
| `README.md` | 总入口、架构、快速开始、口径 | ✅ 已刷新（公开仓库、后台巡检、模型分工） | 成片后补最终视频链接；可加一句 W2/W6 证据入口 | 保持第一屏「一块板，两个专家」 |
| `docs/PITCH.md` | 申报文案/隐私精确口径 | ✅ 已刷新；claims_lint 守门 | 无 | 问卷/视频字幕沿用 §0.1 口径 |
| `docs/PROJECT.md` | 项目说明与版本演进 | ✅ 已刷新 | 无 | 答辩补充真实用户故事 |
| `docs/EVAL.md` | 实测数字与诚实边界 | 🟡 本轮新增 §3.3 历史审计/看门狗/soak 注记；post-fix 300s 数据待回填 | 回填 post-fix soak 与回填真实厨房 6 场景 4–8h | 把「未测」变「有条件小样本」 |
| `docs/METRICS.md` | 可复算硬数字真源 | 🟡 待重跑 `metrics_report.py` | 重跑 5min | 不手改数字 |
| `docs/SUBMISSION.md` | 投稿对照/清单 | ✅ 已更新（公开、分镜草稿） | 成片后更新最终文件名/链接 15min | 加「提交前 72h 清单」勾选 |
| `docs/SUBMISSION-CHEATSHEET.md` | 一页速查/评审口径 | ✅ 已刷新 | 成片后加 3 行实拍时间码 15min | 评审 5 分钟能看完 |
| `docs/DEMO-SCRIPT.md` | 170s 分镜与拍摄约束 | ✅ 与视频草稿一致 | 补真拍镜头按此拍 2–4h | 前 5 秒加真实钩子 |
| `docs/REVIEW-PACKET.md` | 评审证据包（自动生成） | 🟡 PASS，PENDING=1（成片） | 本轮改动后重跑；成片后 `--strict` 清零 5min | 提交闸门 |
| `docs/S2-EDGE-SOTA-AUDIT-2026-12-22.md` | SOTA/审计历史快照 + 12-23 销项注记 | ✅ 本轮追加销项/复审注记 | 无 | 作为「知错能改 + 实测闭环」证据 |
| `docs/SUBMISSION-READINESS-2026-12-23.md` | 本文件：淘汰阶段复审+总表 | ✅ 本轮已更新 | 每次阶段推进更新 | 内部作战表 |
| `docs/AUDIT-REVIEW-UI-2026-12-21.md` / CRO 审计系列 | UI/交互/声学/营养审计 | ✅ 历史审计 | 无 | 答辩引用「多轮自审」 |
| `docs/ENVIRONMENTS.md` | dev/qa/板端环境与声学边界 | ✅ | 无 | 评委复现入口 |
| `data/board_dynamic_eval.json` | W2 历史审计/预筛/帧差聚合 | ✅ 本轮新增 | 可现场重采真实厨房帧后按同脚本复算 | W2 可复算 JSON |
| `data/board_watchdog_restart_test.json` | W6 kill -9 自恢复实测 | ✅ 本轮新增（3.523s） | 可多次采样取 p95 | W6 硬证据 |
| `data/board_soak_pre_console_fix.json` / `board_soak_24h_pre_console_fix.json` | soak 发现管理台 OOM 的 pre-fix 失败证据 | ✅ 已归档 | 与 post-fix 对比展示闭环 | 诚实工程证据 |
| `data/board_soak.json` | post-fix 294s 基线（SMOKE，console 0 失败 / mem min 81.7MB / restarts 0） | ✅ 已落盘 | 无（24h 由下一项承担） | W6 基线 |
| `data/board_soak_24h_inprogress.json` | post-fix 24h 5 分钟阶段快照（321s PASS 检查点） | ✅ 已落盘（非 24h 终态） | 过夜后更新终态 | W6 中间趋势 |
| `data/board_soak_24h.json/.jsonl` | 24h 长稳 | 🔄 板端运行中，未满 24h | 过夜跑满后 scp 入库改名终态 | W6 成熟度最终证据 |
| `video/zaoling_demo_animatic_draft.mp4` | 170.02s 分镜草稿 | ✅ 已生成并入库（明确 draft） | 替换真拍镜头 3–6h | F5/W4 当前第一优先 |
| `video/storyboard_contact_sheet.png` | 9 格分镜总览 | ✅ | 无 | 传播/答辩一页图 |
| `video/SHOTLIST.md` / `video/shots/README.md` | 分镜表与补拍替换说明 | ✅ | 按编号放真拍镜头 | 降低补拍成本 |
| `assets/demo/*.png` | 视频草稿用真实界面截图 | ✅ 已入库 | 真拍后可保留作叠画 | 不依赖本机 scratch 路径 |
| `data/*.json` + `data/*.jsonl` | 真板延迟/离线/预筛/省电/审计/新 W2/W6 证据 | ✅ 已入库（敏感日志忽略） | 真实厨房动态评测 JSON、post-fix soak | 证据编号与视频时间码对应 |

---

## 4. 脚本总览

| 脚本 | 作用 | 状态 | Todo / 时间 | 升级/获奖建议 |
|---|---|---|---|---|
| `scripts/board_dynamic_eval.py` | 只读解析板端 audit/photos：unknown 率、原因、预筛节省、相邻帧差 | ✅ 本轮新增并真板运行 | 真实厨房 6 场景标签化模式 4–8h | W2 可复算数字出口 |
| `scripts/board_soak.py` | 板端长稳采样：内存/RSS/HWM/线程/温度/负载/audit增长/8750 API 延迟；JSONL+聚合 JSON | ✅ 本轮新增；修内存下限 50MB/console 5s；post-fix 运行中 | 跑满 300s + 24h 过夜 | W6「会不会挂」日志证据 |
| `scripts/board_watchdog.py` | App 看门狗：检测/清 stale busy 锁/写 run_app/重启 launcher/退避 | ✅ 本轮新增；真板 kill -9 3.523s 恢复 | 多次 kill 采样/退避演练 | W6 自恢复硬证据 |
| `scripts/deploy_zaoling.sh` | 板端部署（含 5b 安装 watchdog unit / LD_LIBRARY_PATH / 健康检查） | ✅ 已改并通过部署验证 | 重刷板后复跑 15min | 评委可复现部署 |
| `scripts/claims_lint.py` | 对外口径禁词/必含句/菜谱数字守卫 | ✅ 待本轮复跑 | 每次改文档后 1min | 交稿前最后一跑并贴结果 |
| `scripts/metrics_report.py` | 生成 `data/metrics.json` + `docs/METRICS.md` | ✅ 待重跑 | 5min | W2 可复算真源 |
| `scripts/coverage_report.py` | 菜谱食材覆盖与高频菜可复算 | ✅ 163/82/82/20/20 | 无 | 答辩直接跑 |
| `scripts/review_packet.py` | 评审证据包/测试收集/链校验/PENDING | ✅ PASS PENDING=1 | 成片后 `--strict` 5min | 提交闸门 |
| `scripts/board_preflight.py` | 板端一条命令采集 hostkind=board 证据 | ✅ 已有板端结果 | 成片前可复跑 10min | F2 硬证据 |
| `scripts/board_run.py` (+ `kitchen/board_ui.py`) | 真板主运行：UI/巡检/Omni/语音/省电 | ✅ 后台巡检已支持 | 真板冒烟+录屏 1h | F2/W1 演示主入口 |
| `scripts/make_demo_animatic.py` | 生成 170s 分镜草稿；支持 `video/shots/NN.mp4/png` 替换重渲 | ✅ 已生成草稿 | 用户补镜头后重跑 1–2h | W4 快速迭代成片 |
| `scripts/qa_usb_capture.py` | QA USB 输入路径声学验证 | ✅ 3 轮通过历史 | 重做近端演示 30min | 支撑「QA USB 通过、内置麦待复测」口径 |
| `scripts/golden_path_demo.py` / `journey_demo.py` | 黄金路径回放演示 | ✅ 9 事件链 | 无 | F1 机制主张证据 |
| `scripts/board_power_bench.py` | 真板省电/唤醒 bench | ✅ 有 `board_power_test.json` | 过夜长稳已由 soak 承担 | W6 产品化 |
| `scripts/lan_local_vlm.py` / `dev_setup.sh` / `verify_env.py` | 本地 VLM/开发环境/自检 | ✅ | 无 | 复现入口 |
| `scripts/audio_setup.py` / `dev_audio_loop.py` / `voice_dev.sh` | 本地音频/Omni 回放联调 | ✅ | 无 | 声学边界复现 |

---

## 5. 代码库模块总览

| 模块/目录 | 作用 | 状态 | Todo / 时间 | 升级/获奖点 |
|---|---|---|---|---|
| `kitchen/board_ui.py` | 640×480 UI、主循环、巡检调度、Omni/语音、全局告警、省电 | ✅ P0-1 已修并测 | 真板冒烟 1h | 「切页不脱岗」直接可演示 |
| `kitchen/patrol.py` | 同帧多目标调度、预筛、本地旁证、报告、`model_contrib` | ✅ 已补贡献记录；异常分支保留 target_label/id 与 unknown | 真实厨房动态评测 4–8h | W2/W3 数据出口 |
| `kitchen/state.py` | 双模式时序状态机、宽限、降级、unknown | ✅ | 真实双灶三态样本 2–4h | W1 机制核心 |
| `kitchen/perception.py` / `vision.py` | MiniCPM-V 视觉判定/JSON 约束/本地 VLM 兼容；本轮 timeout/retries 支持环境变量（板端 15s/0 重试） | ✅ 已修并测 | 无 | W3 承重墙 + 快速失败兜底 |
| `kitchen/prefilter.py` | 16×16 帧差预筛、60s 到期强制重判 | ✅ 已修+测；历史审计见 cap 字段 | 真实厨房动态跳过率 2–4h | W2 降本数字 |
| `kitchen/omni_realtime.py` / `omni_aec.py` | MiniCPM-o 实时问答、AEC/低延迟音频、打断重放 | ✅ 顺序多轮/USB 路径通过；内置麦待复测 | 2–4h 重测 | W3 语音亮点 |
| `kitchen/audio.py` / `voice_flow.py` | SenseVoice 口令/提示音/音频事件接口 | ✅ 接口与单测；板端音频分类器未接生产 | 接分类器 1–2d（可选） | roadmap，勿写成已落地 |
| `kitchen/recipes.json` / `cooking.py` / `ingredient_pool.py` | 163 道菜谱确定性检索、做菜会话、三源食材池 | ✅ 82/82 覆盖 | 真拍做菜流程 1–2h | W1 决策时序 + W4 故事 |
| `kitchen/nutrition_memory.py` | 饮食日志/营养粗估/家庭档案/哈希链 | ✅ dev 验证 | 真板审计页补图 1h | W6 家庭记忆 |
| `kitchen/harness.py` + `relation_index.py` | 统一上下文/经验记忆/动作视图/同类换菜 | ✅ | 无 | 工程完整度 |
| `kitchen/console.py` / `photo_inbox.py` / `notifier.py` / `audit_log.py` | 8770 管理台+手机补拍、飞书等通知、哈希事件链；本轮看板只验最近 12 条 + 照片哈希缓存 | ✅ 修 OOM 后 API 1.37–1.66s | 大量审计时继续压测 | W5/W6：过程可查且 447MB 板不 OOM |
| `kitchen/replay.py` | 无板回放判定→动作→事件链 | ✅ | 视频中可用 5s 展示 | F1 防「套壳」证据 |
| `board_app/main.py` | 板端 App 入口/launcher 配置/环境默认值（VLM 15s/0 重试） | ✅ 已改并部署 | 无 | 快速失败避免巡检阻塞 |
| `assets/brand/` + `assets/demo/` + `video/` | 品牌/视频素材/分镜 | ✅ | 真拍替换 3–6h | 品牌统一 + W4 |
| `tests/` | 1927 例：1874 passed / 53 skipped（含真机硬件 skip） | ✅ 全绿 | 新证据可补测 | 可复算工程成熟度 |
| `data/` | 真板延迟/预筛/离线/省电/运行时/动态评测/看门狗/soak 证据 | ✅ / 🔄 post-fix soak 进行中 | 真实厨房动态 JSON、24h soak 满时长 | 证据链可复核 |

---

## 6. 下一步执行顺序（按淘汰阶段收益排序）

### P0 · 今天/4–6h：清零唯一硬缺口（真板实拍成片）

1. 按 `video/SHOTLIST.md` 补拍镜头，放入 `video/shots/`：
   - `01.mp4`：厨房台面/真板，用户说「我出门了」（8–12s）
   - `02.mp4`：真板同帧三目标逐条判定（15–25s）
   - `03.mp4`：设备语音主动汇报「今天厨房一切正常」（6–10s）
   - `04.mp4`：危险反例（`away + 灶热 + 无人 → summon/danger → 语音+推送`；安全拍摄，可用电磁炉/热水蒸汽并如实标注）
   - `05.mp4`：设备旁语音/触屏确认「我在这里」（8–12s；不拍未实现的手机远程确认）
   - `06.mp4`：Omni 边做边问（只拍已验证顺序多轮或 QA USB 近端路径；内置麦打断不写成已通过）
   - `07.mp4`：做菜主流程：拍台面/手机补图→食材池确认→推荐→步骤卡+计时（15–25s）
   - `08.mp4`：管理台/手机看事件 + 哈希链（8–12s）
2. 重跑 `/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/make_demo_animatic.py`，产出替换后的成片并命名 `video/zaoling_demo_final.mp4`。
3. 同步文档并清闸：`metrics_report.py` → `claims_lint.py` → `review_packet.py --strict`（目标 `PENDING=0`）。

### P1 · 1–2 天：把终评分数往上抬

- **真实厨房动态评测（4–8h，0 现金）**：6 场景 × ≥10 帧（开火/关火/蒸汽/人进出/遮挡/断网），固定标签跑默认 VLM+预筛，出可复算 JSON；把当前「历史办公桌 5.1%」替换为真实厨房动态率。
- **24h soak 收尾（过夜，已启动）**：确认 `data/board_soak_24h.json` 持久化到本地仓库；检查内存趋势、温度、重启/退避、日志增长；保持 pre-fix OOM 与 post-fix 对照。
- **声学打断复测（2–4h）**：重测真机内置麦/外放；通过升级口径与镜头，不通过保留「QA USB 3 轮通过 + 内置麦待复测」。
- **真实厨房故事版（2–3h）**：170s 版剪 45–60s 传播版，前 5 秒钩子（「我家厨房请了个灶灵」→ 真板 → 告警 → 回做菜）。

### P2 · 截止前：流程与差异化

- 填作品提交问卷并保存回执（1h；截止 2027-01-15，建议 1 月 10 日前交）。
- 2027-01-09～12 做撞车终扫并附 10 行差异表（2h）。
- 手机远程确认继续标「规划中」；若要做预留 1–2 天并补链路/权限/安全测试后再改口径。

---

## 7. 复现命令

```bash
cd ~/code/zaoling
/opt/homebrew/bin/pytest -q tests/                     # 1927 例：1874 passed / 53 skipped
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/claims_lint.py
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/metrics_report.py
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/coverage_report.py
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/review_packet.py
/opt/homebrew/opt/python@3.12/bin/python3.12 scripts/make_demo_animatic.py
# 板端 W2/W6 复现（只读；不搬运历史照片）
ssh camai 'cd /maixapp/zaoling && python3 scripts/board_dynamic_eval.py --audit data/audit.jsonl --photos-dir data --out /tmp/board_dynamic_eval.json'
ssh camai 'cd /maixapp/zaoling && python3 scripts/board_soak.py --duration 300 --interval 10 --out /tmp/board_soak.json --jsonl /tmp/board_soak.jsonl'
```