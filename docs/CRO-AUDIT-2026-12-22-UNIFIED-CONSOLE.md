# CRO Audit — 灶灵 ZaoLing 统一家庭站（8770 管理台 + `/capture` 手机补拍）

> 审计日期：2026-12-22 · 范围：板端局域网 Web 入口（`kitchen/console.py` 内嵌单文件站）、`/capture` 手机补拍与 `/api/photo/*`。
> 方法：`cro` skill 的 CRO-AUDIT 8 步 / ATF / IA 7 维 / UXO / FTUE；证据先指代码与页面路径；**没有真实漏斗埋点时基线写「未知」，不编造 L_CRO 数值**。
> 关联真源：`kitchen/console.py`、`scripts/console.py`、`scripts/deploy_zaoling.sh`、`docs/CONSOLE.md`、`tests/test_unified_console_cro.py`。

## 结论

- **当前阶段**：已有硬件实机与演示用户（板端 8770 管理台 + 原 8765 手机补拍页），缺真实访问与转化埋点。
- **`L_CRO`（raw / 归一化）**：`N/A` — 无页面级埋点基线，按 skill 不把未知当 0；本轮以体验审计 + 确定性修复建立可测基线。
- **GATE**：PASS（无合规硬伤、无强制分享/暗黑模式；主路径修复已验证）。
- **最大加权损失分项（审计判断）**：Experience / IA / Activation —— 同一局域网两套割裂入口（8770 裸链 vs 8765 带独立 token）、手机补拍页与 App 视觉/语言不一致、空数据缺下一步。
- **本轮先做什么**：P0 统一入口与鉴权 → 统一 IA/视觉/交互 → 可复算回归与统一部署；随后补最小事件埋点再测。
- **预期主指标**：手机用户从统一入口到「补拍上传成功」的完成率；护栏：管理台主路径不回归、错误/穿越/重复仍被正确拒绝、无外链依赖。
- **基线状态**：**未知**（需补埋点；先做定性/顺序上线，不伪造显著性）。

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题 |
|---|---|---:|---|---|
| 到达 | 手机/电脑打开统一入口 | 未知（无埋点） | 旧入口 `:8770/` 与 `:8765/?token=...` 两套 URL | 同一局域网却两个端口、两套口令，用户需记两条链接 |
| 首次理解 | 5 秒内知道「这是什么 / 下一步」 | 未知 | 旧补拍页浅色风格 `帮厨房记食材`，与管理台深青暖橙、灶灵品牌割裂 | IA/品牌语言不一致，像两个产品 |
| 首次成功 | 拍照 → 上传成功 → 回屏收下 | 未知 | 旧页有完整上传/状态/历史；但不在管理台信息架构内 | 入口不可从管理台直达/互链，手机补拍只能靠书签 |
| 重复使用 | 回访看状态/历史 | 未知 | 旧页只读状态/历史可用 | 回访路径与主导航隔离 |

## Loss Breakdown

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 未知 | 未知 | N/A | — | N/A | E3（代码/页面审计） |
| Retention | 未知 | 未知 | N/A | — | N/A | E3 |
| Conversion | 未知 | 未知 | N/A | — | N/A | E3 |
| Referral | 未知 | 未知 | N/A | — | N/A | E3 |
| Experience | 统一单入口、品牌一致、主 CTA 清晰、无死胡同 | 旧：双入口/双 token、视觉割裂、空态无 CTA | 定性高 | — | N/A | E3 |
| Reactivation | 回到统一入口直达补拍/看板 | 旧：依赖旧书签 | 定性中 | — | N/A | E3 |

> 说明：上表不填虚构的实际值；待埋点上线后用真实分子/分母替换并重算 `L_CRO`。

## IA 与主页面检查（改前 → 改后）

- **首屏 5 秒定位**：旧：管理台只讲管理台；补拍页是另一个浅色页 `帮忙补张照片`。新：同一页头 `灶灵 ZaoLing 家庭站` + 副标题 `管理台 + 手机补拍 · 同一个入口 · 离开厨房也盯着灶台`；页头常驻唯一暖橙主 CTA「📷 手机补拍」。
- **核心入口是否全部首屏可见**：6 个任务入口固定顺序：`今日看板 → 拍照入本 → 菜谱与食材 → 场景预设 → 通知与硬件 → 模拟灶灵`（`kitchen/console.py:1157-1162`）；≤6 个，移动端横向滚动且 active 自动居中可见。
- **命名/分类/层级问题**：
  - 用任务语言 `拍照入本`（而非内部 `photo_inbox` / 单独站点），步骤 `拍一张 → 传给灶灵 → 回屏收下`，与管理台和板端 App 同一套「灶灵」称呼；
  - 旧 `8765` 专属 token 链接退役，统一由 8770 一个入口/一套 `--token` 管理（`kitchen/console.py:1972-2000,2066-2130`）。
- **排序/推荐/回访入口**：固定顺序、不随机；`/capture` 深链直接落到拍照 Tab（`initialTab()`，`kitchen/console.py:1377-1381`），Tab 切换同步 URL；页内可一键复制手机补拍链接（自动保留同一 token，`copyCaptureLink`，`kitchen/console.py:1896-1907`）；空看板给出「先拍一张补食材 / 去模拟灶灵体验」下一步（`kitchen/console.py:1445-1449`）。
- **视觉与 App 一致**：补拍 Tab 复用同一深青 + 暖橙 token、真实灶灵 logo、卡片/胶囊/按钮体系；不再出现浅色第二套皮肤；主 CTA 在 `/capture` 页面隐藏页头重复按钮，避免同屏两个主按钮。
- **触控/无障碍**：Tab 与关键按钮 ≥44px；`aria-label`、`role=tab`/`aria-selected`、`aria-live` 状态区；图片放大有 Esc 关闭；错误/空/加载/成功后状态齐全。
- **证据（文件/路径）**：`kitchen/console.py:1150-1265`（统一页头/导航/拍照 Tab）、`:1330-1395`（URL/深链/Tab 同步）、`:1730-1907`（补拍交互 JS）；`tests/test_unified_console_cro.py`（单页、IA、上传/鉴权/穿越回归）。

## Top 问题（按优先级）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法 | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P0 | 管理台 8770 与手机补拍 8765 两个入口、两套 token 策略 | `docs/CONSOLE.md` 旧入口表；`scripts/deploy_zaoling.sh` 旧双服务 | E3 | 统一后减少找路成本与"链接不对"失败 | 8770 单服务同时提供 `/`、`/capture`、`/api/photo/*`；同一 `--token`；旧 8765 部署时停用归档 | 手机补拍上传成功率 | 管理台/API 不回归；旧 8765 不再监听 | `/capture` 200；`/api/photo/*` 鉴权一致；部署脚本只启用 `zaoling-console.service` |
| P0 | 手机补拍页与 App 品牌/视觉割裂 | 旧 `kitchen/photo_inbox.py::UPLOAD_PAGE` 浅色；console 深青暖橙 | E3 | 同一套品牌语言提升信任与完成率 | 同一单文件页 + 深青暖橙 + 灶灵 logo + 家庭语言；手机 `/capture` 直达拍照 Tab | 打开后开始拍照率 | 不改变收件箱验图/去重/幂等 | 统一页面无 `<script src>`/CDN；手机 390px 无横向溢出；截图验收 |
| P1 | 空看板/无记录时没有下一步 | `loadDashboard()` 空态旧文案只有说明 | E3 | 给下一步按钮提升 FTUE 激活 | 空态并排「先拍一张补食材」「去模拟灶灵体验」 | 空态点击率 | 不伪造数据 | 看板渲染包含两按钮且 Tab 正确切换 |
| P1 | 手机补拍可发现性弱 | 旧补拍仅靠书签/外链 | E3 | 页头常驻 CTA + 可复制链接提升回访 | 页头主 CTA + 页内「复制手机补拍链接」；`/capture` 深链 | 复制链接/打开 `/capture` 次数 | 有 token 时复制链接不丢 token | 无 token 时显示 `/capture`；有 token 时 URL 带 `?token=` |
| P2 | 无转化埋点，无法计算真实 L_CRO | 无页面级事件真源 | E1 | 加轻量事件可建基线 | 后续在页面/API 记录 `page_view`/`capture_open`/`capture_upload_success`（不采集照片内容）；本轮先补验收不伪造数字 | 上传完成率 | 隐私：不新增照片出网/不传敏感 | 见下节埋点与验收 |

## 实施与验收（本轮已落地）

- 统一站后端：`ConsoleApp.photo_inbox` 延迟复用 `data_dir/photo_inbox`（`kitchen/console.py:442-453`）；路由 `/capture`、`/api/photo/status|history|photo/<name>|health`、`POST /api/photo/upload`（兼容 `/upload`）；统一鉴权页面/API/POST 全 401，除非同一 `--token`。
- 统一部署：`scripts/deploy_zaoling.sh --apply` 停用/归档 `zaoling-photo-inbox.service` 与旧 `kitchen-*`，仅启用 `zaoling-console.service`，回环健康检查 `/api/dashboard`、`/api/photo/health`、`/capture`，输出唯一入口 `http://<lan>:8770/` 与 `http://<lan>:8770/capture`。
- 回归：`tests/test_unified_console_cro.py`（4 例：单页/IA/品牌、补拍 API、统一 token、部署脚本）+ `tests/test_photo_inbox.py`、`tests/test_cro_v4/6/7`、`tests/test_cro_social_v8.py`、`tests/test_console_realtime_status.py`、`tests/test_p0_feedback_console_metrics.py`、`tests/test_lan_fridge_voice_angles.py`。
- 真机验收（2026-12-22 已执行 `./scripts/deploy_zaoling.sh --apply`）：板端 `zaoling-console.service` active、`launcher.service` active、`zaoling-photo-inbox.service` inactive；`ss` 仅见 `0.0.0.0:8770` 监听，旧 `8765` 连接被拒；旧 unit 归档在 `/root/.config/zaoling/attic/zaoling-photo-inbox.service.legacy.20261223-000659`。局域网验证：`GET /`、`GET /capture` 均 200（同一份 99725 字节 HTML），`GET /api/dashboard`、`GET /api/photo/health`（`{"ok": true, ...}`）、`GET /api/photo/status` 均 200；板端 App 进程运行中（pid 180586）。
- 本地验证：全量 `pytest tests/ -q` → **1809 passed, 53 skipped**；`scripts/claims_lint.py` → **PASS（18 files, 0 violations）**；ego-browser 390×844 `/capture` 复测 activeTab=`拍照入本`、`captureLink=http://127.0.0.1:8799/capture`、页头重复 CTA 已隐藏且桌面 `#btnGoCapture` 已移除、`bodyW=390/winW=390`（无横向溢出，Tab 条内部横向滚动）。

## 后续实验 / 埋点（小流量先顺序上线）

- 先补最小事件：`page_view{page=root|capture, token=0|1}`、`capture_pick{size_bucket}`、`capture_upload{ok|duplicate|error, reason}`、`capture_copy_link`、`dashboard_empty_cta{target}`。只记事件元数据，不记图片内容、不新增公网请求。
- 稳定分流才做 A/B（例如 `/` 默认落地看板 vs 手机 UA 默认落地拍照）；小样本只做前后分阶段对比，不宣称统计显著；主指标 `capture_upload_success / capture_open`，护栏：管理台错误率、401 率、上传拒绝率、重复率、移动端横向溢出。

## 2026-12-23 迭代补充：拍照入本并入「菜谱与食材」

- **IA 收敛**：顶部由 5 个任务入口组成——`今日看板 → 菜谱与食材 → 场景预设 → 通知与硬件 → 模拟灶灵`；「拍照入本」不再单独占 Tab，收进「菜谱与食材 → 家里的食材本」管理区，`/capture` 深链落到该 Tab 并聚焦管理区。
- **管理能力**：PC 本地可直接维护食材本（手动输入/逗号多值/别名归一/去重、常见食材池点选、详情改备注、移除）并选择本地图片上传；手机同一链接拍照上传；照片待收/历史支持详情（大小/时间/SHA-256/状态）、大图、删除；手机端 760px 以下拍照入本列排到最前。
- **新增数据/接口**：`data_dir/pantry.json`（原子写）+ `/api/pantry`、`/api/pantry/items`、`/api/pantry/update`、`/api/pantry/remove`；`/api/photo/detail`、`/api/photo/delete`（删除写 `upload_deleted` 留痕事件，不改写 `consumed.jsonl`，历史自动过滤）。
- **验证**：全量 pytest **1810 passed, 53 skipped**；`claims_lint.py` PASS；板端 `--apply` 部署后 `/`、`/capture`、`/api/pantry`、`/api/photo/health`、`/api/dashboard` 均 200；页面 5 个 Tab 且 `pantryPanel` 位于 `tab-recipes` 内；390×844 `/capture` 聚焦管理区、拍照列在食材清单之前、无横向溢出（bodyW=390）。

## 2026-12-23 二次迭代：手机补拍独立成页、管理台去掉页头按钮

- 管理台 `/` 页头移除「📷 手机补拍」按钮；「菜谱与食材 → 家里的食材本」保留状态行、可点击/可复制的 `/capture` 链接、「复制手机上传链接」「刷新」、PC 食材本管理与本机选图导入。
- `/capture` 改为独立手机补拍页（`CAPTURE_PHONE_HTML`）：仅保留品牌页头、家里的食材本状态、三步引导、拍照/选图上传、待收/历史照片（详情/大图/删除）与技术计数；不再渲染管理台 Tab/看板/菜谱/食材本管理。与管理台同品牌、同上传界面语言、同源 `/api/photo/*`、同 `--token`。

## 2026-12-23 菜谱详情可达性

- 「菜谱与食材」不再只展示摘要：全部 163 道菜谱均为 `<button class="recipe recipe-open">`，点击/键盘 Enter 打开 `#recipeModal` 详情弹层（完整步骤、主料/食材/另需、定时提醒）；`GET /api/recipes` 不再截断 80 道；新增 `GET /api/recipes/detail?name=`。
- 验收：`tests/test_unified_console_cro.py::test_all_recipes_clickable_and_detail_modal` 逐一验证 163 道均可打开详情；ego-browser 桌面/390px 实测 163 张可点卡片、弹窗步骤/定时提醒渲染正常、Esc 可关、无横向溢出。

## 2026-12-23 记录与报告：证据可复核、材料可复现

- 管理台新增第 6 个 Tab「记录与报告」：复核结论卡 + 5 项复核清单 + 带截图证据时间线（巡检/烹饪筛选、带图筛选、分页加载）+ 复核详情弹层 + 人工复核（已复核/需跟进/取消，写 `audit_reviews.json`，不改审计链）+ 报告导出（全量内嵌截图 HTML / 今日日报 Markdown / CSV）。
- 截图证据直达业务界面：今日看板最近事件显示缩略图；菜谱详情新增「做菜实拍复核」网格（按 `meta.dish` 匹配做菜步骤截图）。
- 证据链：`GET /api/audit`、`GET /api/audit/photo/<name>`、`POST /api/review/mark`、`GET /api/report/daily.md`；全部走统一 token；截图端点 basename+后缀白名单。
- 实测（板端数据 234 条）：哈希链 234/234 OK、照片证据 234/234 SHA-256 通过、196/196 轮巡检带图、34/34 条菜谱事件带图、今日证据 110 条；桌面与 390px 无横向溢出。
