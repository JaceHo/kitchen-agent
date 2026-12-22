# 灶灵管理台（ZaoLing Console）

> 单文件 HTML + Python 标准库 HTTP 服务，挂在局域网端口，手机 / 电脑浏览器直接打开。
> 代码真源：`kitchen/console.py`（后端 + 内嵌页面）、`scripts/console.py`（CLI 启动器）。
> **纯标准库、零第三方依赖、无 CDN/框架/外链资源**；板端（Linux/maixcam2）与 Mac dev 同一套代码。

## 0. 手机入口（板端局域网，当前实测可访问）

| 用途 | 地址 | 说明 |
|---|---|---|
| 手机查看 / 管理台 | **http://192.168.31.186:8770/** | 今日看板 / 场景预设 / 菜谱与食材 / 通知与硬件 / 模拟灶灵 |
| 手机补拍上传 / 回看 | **http://192.168.31.186:8765/?token=<PHOTO_INBOX_TOKEN>** | 补拍上传页（拍照/选图 → 上传 → 回板子点「收补图」），也看状态与历史；token 在板端 `/root/.config/zaoling/photo_inbox.env`（同网段防误入口令，勿公开外传） |
| 板载前屏 App | launcher 里的 **灶灵 ZaoLing** | 真正的前端交互（640×480 触屏 + 语音 + 补光灯 + 屏幕） |

> 一键部署（推荐，等价安装/替换/升级）：`./scripts/deploy_zaoling.sh --apply`
> 会同时替换后端、前屏 App、systemd 管理台 `zaoling-console.service`、systemd 手机补拍 `zaoling-photo-inbox.service`，并重启 launcher 拉起新版 App；可反复执行。`scripts/deploy_qa.sh` 是同一脚本的兼容入口。

## 1. 启动

```bash
# 本机 dev（只监听 127.0.0.1，默认端口 8770）
python3 scripts/console.py

# 局域网 / 板端（0.0.0.0，手机同一 Wi-Fi 打开终端打印的 URL）
python3 scripts/console.py --lan --port 8770

# 局域网建议带访问口令（header X-Console-Token 或 ?token=）
python3 scripts/console.py --lan --token "$KITCHEN_CONSOLE_TOKEN"

# 板端常用（数据目录 / 菜谱路径可覆盖）
ssh camai 'cd /maixapp/zaoling && python3 scripts/console.py --lan --port 8770 \
  --data-dir /maixapp/zaoling/data'
```

板端正式运行由 systemd 托管（不靠手工 nohup）：
`/etc/systemd/system/zaoling-console.service`（`--lan --port 8770 --data-dir /maixapp/zaoling/data`，`Restart=always`），
手机补拍为 `/etc/systemd/system/zaoling-photo-inbox.service`（`8765`）；
两者由 `./scripts/deploy_zaoling.sh --apply` 自动安装/刷新/重启并做健康检查。

参数与优先级：

| 参数 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `--host` | — | `127.0.0.1` | 指定监听地址 |
| `--lan` | — | 关 | 等价 `--host 0.0.0.0`，并打印局域网 IP URL |
| `--port` | `KITCHEN_CONSOLE_PORT` | `8770` | 端口被占用返回 rc=2 |
| `--data-dir` | `KITCHEN_DATA_DIR` 或 `ROOT/data` | 仓库 `data/` | 读取 `audit.jsonl` / `ui_events.jsonl` / `board_state.json` / `household.json` 等 |
| `--recipes` | — | `kitchen/recipes.json` | 菜谱库路径 |
| `--token` | `KITCHEN_CONSOLE_TOKEN` | 空（不校验） | 设置后所有 `/api/*` 与首页 `/` 需带 `?token=` 或 `X-Console-Token` |

> 安全默认：默认只绑 `127.0.0.1`；用 `--lan` 暴露给同网段手机时请配 `--token`。页面不会回显任何密钥值，只显示通知通道「已配置/未配置」。

## 2. 五个 Tab

### ① 今日看板
- 今日巡检次数、风险事件（warn / danger / unknown）、确认次数、VLM 调用数、预筛跳过数与节省率（读取巡检报告/事件元数据，缺数据如实显示 0）；
- 今日做菜道数 / 完成数、营养粗估（±30% 粗估、缺口与家庭成员标签，非医疗）；
- 设备实时状态（读取 `board_state.json.updated_ts`、最新 `audit.jsonl`、最新 `ui_events.jsonl` 的最新鲜心跳，90s 内为在线；结合 `mode` 显示「值守中 / 离开厨房」，近期 `power_*` 事件显示「休眠省电中 / 降亮待机中 / 已唤醒」；超时显示「离线」，无心跳显示「等待板端心跳」，不再用旧上电事件误报「待机/未连接」）；
- 页头展示官方透明底灶灵图标（内嵌 `board_app/icon.png`，同时作为 favicon）；顶部连接胶囊每 2 秒轮询 `/api/status`，显示「实时在线 · 时刻 · RTT」，请求失败显示「连接中断」；
- 审计哈希链校验结果（`verify_audit_chain`：ok / count / broken_at / reason）；
- 最近事件时间线；
- 导出：`CSV`（UTF-8 BOM，Excel 直接打开不乱码）与 `HTML` 复盘报告（复用 `audit_report.build_html`）；
- 页面每 12 秒自动刷新看板数据，连接状态/时钟独立高频刷新。

### ② 场景预设
5 套家庭场景预设（真源 `kitchen/household_presets.py`）：

| 预设 | 适用 | 安全参数（灶热阈值 / 离画框宽限 / 离开厨房返回宽限 / 确认窗口） | 休眠（降亮/熄屏） | 饮食成员与偏好 |
|---|---|---|---|---|
| `family3` 三口之家 | 默认家庭 | 0.5 / 60s / 30s / 90s | 30s / 90s | 成年男+成年女+学龄儿童，避辣 |
| `elder` 有老人 | 老人同住 | 0.5 / 45s / 25s / 90s | 30s / 90s | 老年人+成年一般 |
| `kids` 亲子 | 有小孩 | 0.5 / 60s / 30s / 90s | 20s / 60s | 成年一般+学龄儿童，避辣 |
| `solo` 独居 | 单人 | 0.5 / 45s / 20s / 90s | 20s / 60s | 成年一般 |
| `demo` 演示 | 评委现场快节奏 | 0.5 / 30s / 15s / 90s | 15s / 45s | 成年一般+成年女 |

- **预览**：先看将写入的变更（含当前备份预览；无预设时显示「板端默认参数（无预设）」）；
- **应用**：写入 `household.json`、`diet_profile.json`、`resume.json.preferences`（成员/忌口/音色），并把上一套备份到 `household_prev.json`；
- **恢复上一套**：从 `household_prev.json` 还原；
- 安全/休眠/音色参数在板端 App 下次启动或运行时应用（`state.apply_runtime_limits` + 预设音色 instruction）；模拟灶灵会立刻按当前预设宽限演算。

### ③ 菜谱与食材
- 菜谱总数（163 道）、菜谱库文件体积（bytes / KiB）；
- 实时调用 `cooking.coverage_stats()` 计算常见食材池覆盖（82/82，ratio 1.0）与演示高频 20 样覆盖；
- 搜索菜名 / 食材；展示每道菜耗时、标签、需要食材、步骤数；
- 常见食材池 chips（82 个），数据缺失时回退 `data/metrics.json`。

### ④ 通知与硬件
- 通知通道状态：Server酱 / WxPusher / 企业微信（预留）——只显示是否配置，不回显密钥；
- 设备状态摘要（与看板同源）；
- 语音（巡检沉稳男声 / 菜谱亲切女声）、安全宽限、闲时省电参数；
- **声光电屏反馈规范表**：直接读取 `kitchen.feedback.spec_rows()`，与 `docs/FEEDBACK-SPEC.md` 同源；
- Wake 预览耗时（读取 `data/board_power_test.json`）。

### ⑤ 模拟灶灵（评委不接硬件也能演示）
确定性状态机（不调用模型、不写真实 `audit.jsonl`、不触发真实硬件）：

- 按钮：`离开厨房（我出门了）`、`灶台开火`、`今天吃什么`、`我在这里`、`回到厨房`、`关火`、`等 30 秒`、`等 60 秒`、`重置`；
- 可选输入食材（如 `西红柿,鸡蛋`），调用 `cooking.recommend` 推荐两道菜并标注缺料；
- 逻辑时钟快进：例如 `apply demo` → 离开厨房宽限 15s → 点「等 30 秒」直接升级 `danger`，展示对应 feedback cue（红屏 + 3 闪 + 三连急促音）与建议动作 `screen_alert / voice_callout / push`；
- 点「我在这里」进入确认窗口（90s safe）；再次离开并超窗才会重新告警。

**评委 60 秒演示路径**：场景预设选「演示」→ 应用 → 模拟灶灵点「灶台开火」→「离开厨房（我出门了）」→「等 30 秒」→ 看到 danger + cue → 点「我在这里」→ 回看板看事件与导出。

## 3. HTTP API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 单文件内嵌 HTML 管理台（内嵌真实品牌 logo 与 favicon） |
| GET | `/favicon.ico` | 官方透明底灶灵 PNG 图标（`board_app/icon.png`） |
| GET | `/api/dashboard` | 今日看板数据（`{date, now, patrol_rounds, risk_events, risk_by_level, ack_count, vlm_calls, prefilter, cook_started, cook_done, dishes_today, diet, device, recent_events, audit_total, chain, has_audit}`；`device` 为实时心跳状态） |
| GET | `/api/status` | 实时连接状态 `{ok, now, now_time, device}`；`device.online` 为 `true/false/null`（在线/离线/等待心跳），含 `heartbeat_source`、`heartbeat_age_sec`、`fresh_window_sec` 等字段 |
| GET | `/api/presets` | 预设列表、当前生效/备份、默认值 |
| POST | `/api/presets/preview` | body `{preset}` → 预览将变更 |
| POST | `/api/presets/apply` | body `{preset}` → 应用并备份 |
| POST | `/api/presets/restore` | 恢复上一套 |
| GET | `/api/recipes?q=` | 菜谱列表/搜索、覆盖、体积 |
| GET | `/api/notify` | 通知通道、设备、音色、安全、省电、反馈规范 |
| GET | `/api/sim` | 模拟器当前快照（含按钮/回答/历史/日志时钟） |
| POST | `/api/sim/action` | body `{action, ingredients?}` → 推进状态机并返回快照 |
| POST | `/api/sim/reset` | 重置模拟器 |
| GET | `/api/export.csv` | 导出今日 CSV（UTF-8 BOM；列：`record_type,date,time,ts,kind,action,title,summary,risk,dish,hash,meta_json`） |
| GET | `/api/export.html` | 导出今日 HTML 复盘报告（含灶灵品牌页头） |

## 4. 测试与冒烟

```bash
/opt/homebrew/bin/python3.12 -m pytest tests/test_p0_feedback_console_metrics.py tests/test_console_realtime_status.py -q
# 手工冒烟（另开终端）
python3 scripts/console.py --port 8770 --data-dir data
curl -s http://127.0.0.1:8770/api/dashboard | python3 -m json.tool | head
curl -s -X POST http://127.0.0.1:8770/api/presets/apply -H 'Content-Type: application/json' -d '{"preset":"demo"}'
```

## 5. 诚实边界

- 管理台是**只读观测 + 预设/模拟器写入**，不远程控制真实灶台硬件；模拟灶灵的结果不会进入真实审计链；
- 营养数据按 2 人份食材类别粗估 ±30%，只作日常参考，非医疗建议；
- 手机远程确认闭环（推送一键「我在这里」回写板端）为规划中 P1；当前确认在板端触屏/语音与管理台模拟器内完成；
- 板端 App 重启后才会加载管理台刚写入的预设运行参数（模拟器与下次启动立即生效）。