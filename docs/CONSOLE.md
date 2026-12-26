# 灶灵 ZaoLing 管理台（Console + 手机补拍）

> 页头与产品口径统一为**三模式**：巡检模式（灶台哨兵）+ 烹饪模式（灶台私厨）+ 语音模式（临时问灶灵，问完自动回原模式）。管理台仍是观测/预设/模拟器 + 食材本管理，不远程控制真实灶台硬件。

> 一个端口、一套鉴权：`/` 是电脑管理台，`/capture` 是独立的手机补拍页（不在管理台页内，但同品牌、同上传界面语言、同源 API、同 `--token`）；手机和电脑打开同一个局域网地址即可。
> 代码真源：`kitchen/console.py`（后端 + 内嵌页面）、`kitchen/photo_inbox.py`（补拍收件箱逻辑，已嵌入统一站）、`scripts/console.py`（CLI 启动器）。
> HTML/CSS/JS 全部内嵌、无 CDN/框架/外链资源；HTTP 只用 Python 标准库，补拍验图沿用板端已有的 Pillow（`kitchen/photo_inbox.py` 原有依赖）；板端（Linux/maixcam2）与 Mac dev 同一套代码。

## 0. 统一入口（板端局域网，当前实测可访问）

| 用途 | 地址 | 说明 |
|---|---|---|
| 统一入口（电脑管理台） | **http://192.168.31.186:8770/** | 今日看板 / 记录与报告（截图证据复核 + 报告导出） / 菜谱与食材（含家里的食材本） / 场景预设 / 通知与硬件 / 模拟灶灵 |
| 手机补拍独立页（同站点同服务） | **http://192.168.31.186:8770/capture** | 独立手机页（不含管理台 Tab/看板；拍照/选图 → 上传 → 回灶灵屏幕点「收补图」→ 照片详情/删除）；与管理台同品牌、同上传界面、同源 `/api/photo/*` 与同一 `--token`；不再需要 8765 第二端口或单独 token |
| 板载前屏 App | launcher 里的 **灶灵 ZaoLing** | 真正的前端交互（640×480 触屏 + 语音 + 补光灯 + 屏幕） |

- 手机与电脑共用同一服务地址但页面独立：管理台页头**不再放手机补拍按钮**；在「菜谱与食材 → 家里的食材本」里复制/点击 `http://<lan>:8770/capture` 链接，手机打开的是独立手机补拍页（同端口、同 `--token`、同品牌与上传界面；管理台内保留 PC 导入与食材本管理）。
- 板端**只运行一个** systemd 服务 `zaoling-console.service`（端口 8770，同时承载管理台与 `/capture` 补拍、`/api/photo/*` API）；原 8765 独立 `zaoling-photo-inbox.service` 已退役，部署脚本会停用并把 unit 归档到 `/root/.config/zaoling/attic/`，历史照片目录 `/maixapp/zaoling/data/photo_inbox` 原样复用。

> 一键部署（推荐，等价安装/替换/升级）：`./scripts/deploy_zaoling.sh --apply`
> 一次替换后端、前屏 App、统一站服务 `zaoling-console.service` 并重启 launcher 拉起新版 App；会先停用/归档旧的 `zaoling-photo-inbox.service` 与更早的 `kitchen-*` 单元；可反复执行。`scripts/deploy_qa.sh` 是同一脚本的兼容入口。

## 1. 启动

```bash
# 本机 dev（只监听 127.0.0.1，默认端口 8770）
python3 scripts/console.py

# 局域网 / 板端（0.0.0.0，手机同一 Wi-Fi 打开终端打印的 URL）
python3 scripts/console.py --lan --port 8770

# 局域网建议带访问口令：整站（管理台 + /capture + /api/photo/*）统一校验
python3 scripts/console.py --lan --token "$KITCHEN_CONSOLE_TOKEN"

# 板端常用（数据目录 / 菜谱路径可覆盖）
ssh camai 'cd /maixapp/zaoling && python3 scripts/console.py --lan --port 8770 \
  --data-dir /maixapp/zaoling/data'
```

板端正式运行由 systemd 托管（不靠手工 nohup）：
`/etc/systemd/system/zaoling-console.service`（`--lan --port 8770 --data-dir /maixapp/zaoling/data`，`Restart=always`）——
**只此一个服务**同时提供管理台 `/`、手机补拍 `/capture` 与 `/api/photo/*`（补拍根目录自动取 `data_dir/photo_inbox`，即 `/maixapp/zaoling/data/photo_inbox`）；
由 `./scripts/deploy_zaoling.sh --apply` 自动安装/刷新/重启并做健康检查（`/api/dashboard`、`/api/photo/health`、`/capture`）。
旧 8765 独立补拍服务不再安装，部署时会停用/归档。

参数与优先级：

| 参数 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `--host` | — | `127.0.0.1` | 指定监听地址 |
| `--lan` | — | 关 | 等价 `--host 0.0.0.0`，并打印局域网 IP URL |
| `--port` | `KITCHEN_CONSOLE_PORT` | `8770` | 端口被占用返回 rc=2 |
| `--data-dir` | `KITCHEN_DATA_DIR` 或 `ROOT/data` | 仓库 `data/` | 读取 `audit.jsonl` / `ui_events.jsonl` / `board_state.json` / `household.json` 等 |
| `--recipes` | — | `kitchen/recipes.json` | 菜谱库路径 |
| `--token` | `KITCHEN_CONSOLE_TOKEN` | 空（不校验） | 整站统一鉴权：设置后 `/`、`/capture`、所有 `/api/*`（含 `/api/photo/*` 与 `/api/photo/upload`）均需带 `?token=` 或 `X-Console-Token` |

> 安全默认：默认只绑 `127.0.0.1`；用 `--lan` 暴露给同网段手机时请配 `--token`。页面不会回显任何密钥值，只显示通知通道「已配置/未配置」。

## 2. 六个 Tab（管理台 IA）

顶部固定 6 个任务入口（≤6 个，首屏可见）：**今日看板 / 记录与报告 / 菜谱与食材 / 场景预设 / 通知与硬件 / 模拟灶灵**；页头只保留实时状态胶囊，不放手机补拍按钮。
**拍照入本不再单独占 Tab**，而是收进「菜谱与食材」里的「家里的食材本」管理区；`/capture` 返回独立的手机补拍页 `CAPTURE_PHONE_HTML`（同品牌、同上传界面语言、同源 API、同 `--token`，不含管理台导航与看板）。

### ① 今日看板
- 今日巡检次数、风险事件（warn / danger / unknown）、确认次数、VLM 调用数、预筛跳过数与节省率（读取巡检报告/事件元数据，缺数据如实显示 0）；
- 今日做菜道数 / 完成数、营养粗估（±30% 粗估、缺口与家庭成员标签，非医疗）；
- 设备实时状态（读取 `board_state.json.updated_ts`、最新 `audit.jsonl`、最新 `ui_events.jsonl` 的最新鲜心跳，90s 内为在线；结合 `mode` 显示「值守中 / 离开厨房」，近期 `power_*` 事件显示「休眠省电中 / 降亮待机中 / 已唤醒」；超时显示「离线」，无心跳显示「等待板端心跳」，不再用旧上电事件误报「待机/未连接」）；
- 页头展示官方透明底灶灵图标（内嵌 `board_app/icon.png`，同时作为 favicon）；顶部连接胶囊每 2 秒轮询 `/api/status`，显示「实时在线 · 时刻 · RTT」，请求失败显示「连接中断」；
- 审计哈希链校验结果（`verify_audit_chain`：ok / count / broken_at / reason）；
- 最近事件时间线：每条事件左侧显示**证据截图缩略图**（巡检 / 做菜步骤 / 食材池 / 选菜 / 饮食），点击看大图；无图或截图缺失时如实显示「无图 / 缺图 / 校验异常」占位，不伪造截图；数据来自 `/api/dashboard` 的 `recent_events[].photo_name / photo_status / photo_ok`；
- 导出：`CSV`（UTF-8 BOM，Excel 直接打开不乱码）与 `HTML` 复盘报告（复用 `audit_report.build_html`，内嵌截图证据）；
- 页面每 12 秒自动刷新看板数据，连接状态/时钟独立高频刷新。

### ② 记录与报告（SOTA 复核 / 证据 / 报告）
竞赛初审看重「过程可查 + 材料可复现」：管理台不能只有聚合数字，必须把**原始证据记录下来、可复核、可导出成可复现材料**。本 Tab 对应板端「记录」页 + `scripts/audit_report.py` 的报告能力，并补上管理台侧的人工复核闭环：
- **复核结论卡 + 复核清单**：自动校验并展示 5 项——哈希链完整性（`verify_audit_chain`）、照片证据校验（`verify_photos`，逐张 SHA-256）、巡检带图证据（x/y 轮巡检带有效截图 + 风险巡检次数 + 我在这里确认次数）、菜谱步骤带图证据（食材池/选菜/做菜 x/y 条带图 + 做菜带图数）、报告可导出；结论按完整 / 缺图 / 断裂 / 无记录分色显示；
- **记录指标**：审计记录总数（按类型拆分）、带截图证据 x/y、复核进度（已复核 / 待复核 / 需跟进）、今日证据条数与今日带图数；
- **证据时间线**：最新在前，每条记录显示巡检 / 烹饪 / 截图缩略图、类型、风险胶囊、复核状态、菜名、标题摘要、时间、记录哈希短码；支持按类型筛选（全部 / 巡检 / 烹饪（食材池/选菜/做菜） / 饮食）、按复核状态筛选（全部状态 / 待复核 / 已复核 / 需跟进）、仅看带有效截图、分页「加载更多」；
- **复核详情弹层**（`#auditModal`，`role="dialog"`）：大图证据（点击可全屏 `#viewer`）、事件摘要、结构化关键信息（巡检风险/点位/异常；做菜菜名/第 N/M 步/触发方式/灶灵回复；食材池/选菜结果）、记录哈希、前一条哈希、截图声明哈希、原始元数据 JSON 折叠；
- **人工复核**：可写 300 字内复核备注并「标记已复核 / 标记需跟进 / 取消标记」。复核标记写入管理台独立账本 `data_dir/audit_reviews.json`（`POST /api/review/mark`），**不写回 `audit.jsonl`、不改变审计哈希链**；列表与筛选立即反映；
- **报告导出**（按钮均自动带统一 token）：`导出复盘 HTML`（`/api/export.html`，默认全部记录、内嵌证据截图）、`今日日报 MD`（`/api/report/daily.md`：今日巡检/风险/确认/VLM/预筛/做菜/营养/设备 + 证据复核 + 今日事件列表 + 粗估边界说明）、`复盘 CSV`（`/api/export.csv`）；
- **截图也进入巡检与烹饪步骤**：
  - 今日看板最近事件直接显示缩略图；
  - 所有巡检/烹饪证据截图可在记录时间线直接预览，按类型筛选「巡检」或「烹饪」即可逐条复核；
  - 菜谱详情弹层新增「做菜实拍复核」区：按 `meta.dish` 匹配最近做菜/步骤核对截图（最多 8 条），显示第 N/M 步与时间，点击可看大图；没有实拍记录时不显示该区；
- 截图端点 `GET /api/audit/photo/<name>` 只允许 `audit_photos/` 下的 basename + 图片后缀白名单，沿用整站统一 `--token` 鉴权。

### ③ 菜谱与食材（含「家里的食材本」管理区）
- 菜谱总数（163 道）、菜谱库文件体积（bytes / KiB）；
- 实时调用 `cooking.coverage_stats()` 计算常见食材池覆盖（82/82，ratio 1.0）与演示高频 20 样覆盖；
- 搜索菜名 / 食材；展示每道菜耗时、标签、需要食材、步骤数；
- **全部菜谱可点开详情**：列表不截断（全部 163 道均渲染为可点击/键盘可达按钮，带「查看做法 →」提示）；点击打开同品牌详情弹层（`#recipeModal`，`role="dialog"`），显示耗时/步数/标签、主料、食材、另需、完整编号步骤与灶灵定时提醒，来源标注 `kitchen/recipes.json` 真值库；支持关闭按钮、点遮罩与 Esc 关闭，并把焦点还给原卡片；若这道菜有做菜审计记录，还会显示「做菜实拍复核」截图网格；
- 常见食材池 chips（82 个），数据缺失时回退 `data/metrics.json`；
- **家里的食材本（原「拍照入本」Tab 已并入本页）**：与板端 App 同一套深青 + 暖橙视觉；页内提供「复制手机上传链接」（有 `--token` 自动带同一 token）和「刷新」。
  - **PC 本地管理食材本**：输入食材（支持逗号一次加多个，番茄→西红柿等别名自动归一、去重），点常见食材池 chips 快速加入；每个食材可「详情」查看来源/加入时间、编辑备注（如「还剩 2 个」）或「×」移除；数据落 `data_dir/pantry.json`（原子写，管理台/板端共用真源）：板端启动或进入/切回烹饪模式自动载入，相机识别、手机补图收下、口述增删同步回写这份食材本；
  - **PC 本地导入照片**：管理台「拍照入本 · 电脑端导入」直接选图上传；手机请打开独立补拍页 `/capture`（调用相机 `capture="environment"`），同一套三步流程 `拍一张 → 传给灶灵 → 回屏收下`、大图自动压缩（>2.5MB 压到 ≤1600px JPEG）、上传进度/中文错误提示/重复图提示；
  - **照片管理**：待收 / 已并入列表每行可「详情」（大图 + 文件名 + 大小 + 时间 + SHA-256 + 状态）、查看大图、删除（`POST /api/photo/delete`，仅删收件箱文件并写 `upload_deleted` 留痕事件，不改写 `consumed.jsonl`）；
  - 管理台状态区显示待收数量、已并入数量、可复制/点击的 `/capture` 链接、「复制手机上传链接」与「刷新」；独立手机补拍页同样展示待收/已并入、最近 30 张历史、照片详情/删除与技术计数折叠区；
  - 接口全部同源：`POST /api/photo/upload?name=...`、`GET /api/photo/status`、`GET /api/photo/history`、`GET /api/photo/detail?name=`、`POST /api/photo/delete`、`GET /api/photo/photo/<name>`、`GET /api/photo/health`（兼容 `POST /upload` 别名）及 `/api/pantry*`；收件箱仍复用 `kitchen/photo_inbox.py` 的验图/去重/幂等消费逻辑。

### ④ 场景预设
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

### ⑤ 通知与硬件
- 通知通道状态：**飞书机器人（默认）** / Server酱 / WxPusher / 企业微信（预留）——只显示是否配置与默认标记，不回显密钥或 open_id；
- **发送飞书测试**按钮：`POST /api/notify/test` 复用 `kitchen.notifier` 的真实投递逻辑（`tenant_access_token` → `im/v1/messages`，业务 `code==0` 才算成功），失败如实提示；
- 飞书凭据只从环境变量读取：`FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_OPEN_ID`（板端 `/root/.config/zaoling/map.env`，600；`FEISHU_OWNER` 作为兼容别名）；
- 设备状态摘要（与看板同源）；
- 语音（巡检沉稳男声 / 烹饪亲切女声）、安全宽限、闲时省电参数；
- **声光电屏反馈规范表**：直接读取 `kitchen.feedback.spec_rows()`，与 `docs/FEEDBACK-SPEC.md` 同源；
- Wake 预览耗时（读取 `data/board_power_test.json`）。

### ⑥ 模拟灶灵（评委不接硬件也能演示）
确定性状态机（不调用模型、不写真实 `audit.jsonl`、不触发真实硬件）：

- 按钮：`离开厨房（我出门了）`、`灶台开火`、`今天吃什么`、`我在这里`、`回到厨房`、`关火`、`等 30 秒`、`等 60 秒`、`重置`；
- 可选输入食材（如 `西红柿,鸡蛋`），调用 `cooking.recommend` 推荐两道菜并标注缺料；
- 逻辑时钟快进：例如 `apply demo` → 离开厨房宽限 15s → 点「等 30 秒」直接升级 `danger`，展示对应 feedback cue（红屏 + 3 闪 + 三连急促音）与建议动作 `screen_alert / voice_callout / push`；
- 点「我在这里」进入确认窗口（90s safe）；再次离开并超窗才会重新告警。

**评委 60 秒演示路径**：场景预设选「演示」→ 应用 → 模拟灶灵点「灶台开火」→「离开厨房（我出门了）」→「等 30 秒」→ 看到 danger + cue → 点「我在这里」→ 回看板看事件与导出。

## 3. HTTP API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 单文件内嵌 HTML 管理台（6 Tab；内嵌真实品牌 logo 与 favicon） |
| GET | `/capture` | 独立的手机补拍页（`CAPTURE_PHONE_HTML`：同品牌/上传界面/同源 API/同 `--token`，不含管理台导航与看板） |
| GET | `/favicon.ico` | 官方透明底灶灵 PNG 图标（`board_app/icon.png`） |
| GET | `/api/recipes?q=` | 菜谱列表与食材池覆盖（`items` 返回全部匹配项，不再截断 80 道） |
| GET | `/api/recipes/detail?name=...` | 单道菜谱完整详情（耗时 / 标签 / 食材 / 主料 / 另需 / 步骤 / 定时提醒；不存在返回 404） |
| GET | `/api/photo/status` | 补拍收件箱状态（待收 / 已并入 / 请求 / 收到 / 重复 / 拒绝 / `waiting_rows`） |
| GET | `/api/photo/history` | 最近 30 张已并入食材本的照片（只读；管理台已删除的按 `upload_deleted` 事件过滤） |
| GET | `/api/photo/detail?name=...` | 单张照片详情（bytes / mtime / sha256 / waiting / merged；basename 校验） |
| POST | `/api/photo/delete` | body `{name}` → 删除收件箱文件并留痕；不存在/穿越返回 404 |
| GET | `/api/photo/photo/<name>` | 补拍缩略图/原图（basename 穿越防护 + 后缀白名单） |
| GET | `/api/photo/health` | 统一站补拍健康检查 `{ok, pending, consumed, waiting, merged, ...}` |
| POST | `/api/photo/upload?name=...` | raw body 上传照片（与 `/upload` 别名同处理；沿用 `PhotoInbox.receive` 验图/去重；超过 12MB 返回 413） |
| GET | `/api/pantry` | 家里的食材本列表 `{ok, items, count, sources, updated_at}` |
| POST | `/api/pantry/items` | body `{names, source?, note?}` → 添加/合并食材（逗号拆分、别名归一、去重） |
| POST | `/api/pantry/update` | body `{name, note}` → 更新食材备注 |
| POST | `/api/pantry/remove` | body `{name}` → 从食材本移除食材 |
| GET | `/api/audit` | 记录与报告：`{total, counts, with_photo, chain, photos, coverage, checks, conclusion, review_counts, today, filter, filtered_total, has_more, items}`；参数 `kind=all\|patrol\|recipe\|diet\|pool\|select\|cook`、`review=all\|pending\|reviewed\|flagged`、`only_photo=1`、`limit`（默认 24，上限 200）、`offset`；`items[]` 含 `photo_name/photo_status/photo_ok/photo_sha256/dish/risk/meta/review` |
| GET | `/api/audit/photo/<name>` | 审计证据截图（只读 `audit_photos/`，basename 穿越防护 + 图片后缀白名单） |
| POST | `/api/review/mark` | body `{hash, status, note?}` → `status=reviewed\|flagged\|unmark`；写 `data_dir/audit_reviews.json`，不改 `audit.jsonl`；返回 `{ok, hash, review, review_counts}` |
| GET | `/api/report/daily.md` | 今日家庭日报 Markdown 下载（巡检/告警/做菜/营养/设备 + 证据复核 + 今日事件） |
| GET | `/api/dashboard` | 今日看板数据（`{date, now, patrol_rounds, risk_events, risk_by_level, ack_count, vlm_calls, prefilter, cook_started, cook_done, dishes_today, diet, device, recent_events, audit_total, chain, has_audit}`；`recent_events[]` 含 `photo_name/photo_status/photo_ok`；`device` 为实时心跳状态） |
| GET | `/api/status` | 实时连接状态 `{ok, now, now_time, device}`；`device.online` 为 `true/false/null`（在线/离线/等待心跳），含 `heartbeat_source`、`heartbeat_age_sec`、`fresh_window_sec` 等字段 |
| GET | `/api/presets` | 预设列表、当前生效/备份、默认值 |
| POST | `/api/presets/preview` | body `{preset}` → 预览将变更 |
| POST | `/api/presets/apply` | body `{preset}` → 应用并备份 |
| POST | `/api/presets/restore` | 恢复上一套 |
| GET | `/api/recipes?q=` | 菜谱列表/搜索、覆盖、体积 |
| GET | `/api/notify` | 通知通道（含默认飞书与就绪状态）、设备、音色、安全、省电、反馈规范 |
| POST | `/api/notify/test` | body `{channel?}` → 发送一条真实测试通知（默认当前通道；凭据缺失/发送失败返回非 200） |
| GET | `/api/sim` | 模拟器当前快照（含按钮/回答/历史/日志时钟） |
| POST | `/api/sim/action` | body `{action, ingredients?}` → 推进状态机并返回快照 |
| POST | `/api/sim/reset` | 重置模拟器 |
| GET | `/api/export.csv` | 导出复盘 CSV（UTF-8 BOM；列：`record_type,date,time,ts,kind,action,title,summary,risk,dish,hash,meta_json`） |
| GET | `/api/export.html` | 导出单文件 HTML 复盘报告（内嵌证据截图、哈希链与照片校验；默认全部记录，`?limit=N` 可限制） |

## 4. 测试与冒烟

```bash
/opt/homebrew/bin/python3.12 -m pytest tests/test_p0_feedback_console_metrics.py tests/test_console_realtime_status.py tests/test_unified_console_cro.py -q
# 手工冒烟（另开终端）
python3 scripts/console.py --port 8770 --data-dir data
curl -s http://127.0.0.1:8770/api/dashboard | python3 -m json.tool | head
curl -s http://127.0.0.1:8770/api/photo/health | python3 -m json.tool
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8770/capture
curl -s -X POST http://127.0.0.1:8770/api/presets/apply -H 'Content-Type: application/json' -d '{"preset":"demo"}'
```

## 5. 诚实边界

- 管理台是**观测/预设/模拟器 + 复核/报告 + 家里的食材本（`data_dir/pantry.json`）本地管理**，不远程控制真实灶台硬件；模拟灶灵的结果不会进入真实审计链；家里的食材本已与板端烹饪模式共用同一份 `data_dir/pantry.json`：管理台编辑、板端启动/进入烹饪自动载入，板端相机/手机补图收下/口述增删回写同一文件；同步发生在启动、进入/切回烹饪时（不打断正在做菜中的当前步骤，也不做局域网实时推送）；
- 人工复核标记（`audit_reviews.json`）是管理台侧复核台账，与设备审计链分离：不会写回 `audit.jsonl`、不参与哈希链计算，也不会同步回板端 App；审计记录本身只由板端追加；
- 手机补拍只写收件箱一张图，不写决策；`collect()`/识别/合并/推荐仍只在设备端；管理台可删除收件箱照片并写留痕事件，不展示固定机位画面；照片只在局域网流转；
- 认证是可选共享口令（`--token`），不是公网级鉴权：不要暴露到公网；板端当前部署未设 token，家庭可信局域网内直接打开 8770 同一入口；
- 营养数据按 2 人份食材类别粗估 ±30%，只作日常参考，非医疗建议；
- 手机远程确认闭环（推送一键「我在这里」回写板端）为规划中 P1；当前确认在板端触屏/语音与管理台模拟器内完成；
- 板端 App 重启后才会加载管理台刚写入的预设运行参数（模拟器与下次启动立即生效）。