# CRO v4 审计与修复 · 640×480 边端 UI + 手机补拍站

日期：2026-12-21
范围：`kitchen/board_ui.py`（松果 CAM 边端触屏）、`kitchen/cooking.py`（计时状态）、
`kitchen/photo_inbox.py`（手机/桌面补拍上传站）。

## 方法与边界

- 按项目既有 CRO 审计框架（IA / UXO / LIFT + 单一主 CTA + 转化损失函数）做「到达后」产品内优化；
  不把增长渠道/召回纳入本轮。
- 证据分三类，不混写：代码断言、自动化测试、真实渲染截图（PIL 按 640×480 几何渲染；
  手机站用 ego-browser 390×844 mobile viewport 实测）。
- 不编造转化率数字；以下「损失」均为可观察的任务阻断/误触/理解成本。

## 边端 640×480：发现 → 修复

| # | 旧问题（用户损失） | v4 修复 | 证据 |
|---|---|---|---|
| E1 | 食材池 >8 样时只显示前 8 块，底部「还有 N 样未显示」被 chip 压住且**无法翻页/处理第 9 样起**，用户会带错误食材池去推荐 | 保持芯片原顺序分页（每页 8 块 2×4）；标题行右侧加 44×44「上页 / 下页」；去掉重叠提示；翻页写 `ui_events.pool_page`；去掉的食材原位显示「已去掉·点恢复」不跳页 | `test_cro_v4.py::test_pool_paging...`；渲染 `03_pool_page1/2` 确认无重叠 |
| E2 | 做菜页计时只在语音说「计时 N 分钟，到点我叫你」，屏上无倒计时/到点状态；用户反复追问或离开 | `CookSession.timer_view()` 提供 idle/running/due/fired 状态；做菜页标题行右侧显示「计时 M:SS / 计时到点」药丸（实时画面与无画面两套布局都显示，不挤占 368×276 预览） | `test_cook_page_shows_timer_countdown_and_fired_state`（running/fired/无实时画面）；渲染 `05_cook_timer/06_cook_timer_done` |
| E3 | 巡检 danger/warn 时底部主 CTA 仍是「立即巡检」，「我在这里」是灰色弱按钮；点了确认后红色告警横幅**不会消失**（旧 `alert` 无清空路径），用户以为确认无效 | 异常态把「我在这里」提升为唯一 ACCENT 主 CTA，「立即巡检」退为深底次按钮；确认后清 `alert`、置 `acknowledged`、状态栏报「已确认：我在这里（90s 内降级）」并恢复巡检主 CTA；新 report/新告警自动复位 | `test_patrol_danger_promotes_ack...`；渲染 `01_patrol_danger` |
| E4 | 空状态「手机补图」与「随口说」都是高饱和实心块，出现双主 CTA | 「随口说」降为 `CARD_LIGHT + BLUE` 次级样式，空状态唯一主 CTA 保持「手机补图」 | 渲染 `02_recipe_empty`；既有 `test_recipe_page_empty_has_upload_and_voice_ctas` 通过 |
| E5 | 记录页选中事件摘要 44 字硬截断；时间线标题 11 字常截成半句 | 摘要按宽度折 2 行（18px band 内 17px 行高）；时间线标题放宽到 12 字并微调字号 | `test_audit_selected_summary_wraps_two_lines...`；`test_audit_review.py` 回归 |
| E6 | 文档/版本埋点仍是 v3 | `LAYOUT_VERSION = "edge-camera-first-v4"`（写入 `page_view.layout`） | 既有布局/埋点测试通过 |

保持不变的边端硬约束：`640×480`、预览 `368×276 @ (16,58)`、右栏 `228px`、底部按钮高 `74px`、
食材 chip `99×48`（≥44px）、翻页键 `44×44`、数字/单位不拆行与中文避头尾折行。

## 手机/桌面补拍站（`UPLOAD_PAGE`）：发现 → 修复

| # | 旧问题（用户损失） | v4 修复 |
|---|---|---|
| P1 | 首屏是原生文件选择框，没有明确的「拍冰箱/橱柜」任务入口；用户不确定点哪、拍什么 | 首屏三步任务条（拍照/选图 → 上传照片 → 回板子点收补图）；虚线大拍摄卡 `label[for=f]` + 相机图标 + 明确文案，输入框视觉隐藏但保留 `#f` |
| P2 | 选图后无预览，拍糊了只能传完再重来；上传按钮始终可点，未选图时报错打断 | 选图即显示 88px 预览 + 文件名/类型/大小；未选图 `#b` 禁用；>12MB 前端先拦并给可执行提示；选图后隐藏拍摄卡、只保留预览与「上传照片」 |
| P3 | 成功只显示一行绿色小字，用户常忽略「还要回板子点收补图」导致食材没并进盘点 | 成功后明确「✓ 已传到板子，还差一步」绿色完成卡 + 「回板子点收补图」指引 + 「再拍一张（冰箱/橱柜）」；步骤条前两步打勾、第 3 步高亮；成功后隐藏重复的主上传按钮，避免重复点击 |
| P4 | 状态卡把 `请求/收到/重复/拒绝/合并` 工程计数直接放主信息层；用户看不懂「收件箱：待收/已用」 | 主文案改用户语言：「已收到 N 张，等板子收图」/「已并入盘点 N 张」/「还没有照片并入盘点」，副文案给下一步；工程计数收进 `<details>技术计数（排障用）` |
| P5 | 历史列表把带 16 位哈希前缀的内部文件名直接显示，且用 `innerHTML` 拼接（LAN 文件名可注入 HTML）；无法看大图 | 用 DOM API + `textContent` 安全渲染；剥离哈希前缀显示可读文件名；相对时间（今天 HH:MM）+「已并入」药丸；点缩略图打开大图查看器，Esc/点遮罩关闭 |
| P6 | `/status`、`/history` 在浏览器侧挂起时永远停在「读取中…」；错误提示是开发式「上传失败：…」 | `fetch` 4 秒 `AbortController` 超时，失败显示「状态暂时读不到（不影响上传）」「历史读取失败，不影响上传」；上传失败保留重试按钮并显示服务端原因 |
| P7 | 桌面/手机长页面无安全区适配，底部按钮可能贴 Home 条 | `viewport-fit=cover` + safe-area padding；全部关键按钮/拍摄卡 ≥44–56px 热区；`aria-live` 状态播报；`details` 折叠 |

保留的上传契约：`#f`（`type="file" accept="image/*" capture="environment"`）、`#b`「上传照片」、
`#msg`、`TOKEN="__TOKEN__"`、`/upload?name=`、`arrayBuffer`、`/status`、`/history`、`/photo/`、
`show()/loadStatus()/loadHistory()/up()` 全局函数名全部不变，既有 ego-browser 测试可直接复用。

## 验证记录

- 新增：`tests/test_cro_v4.py` —— **5 passed**（食材池翻页/原位恢复、做菜计时、巡检确认、
  记录摘要两行、上传页契约与 CRO 钩子）。
- 相关回归（rebase 到 `origin/main eb7cb50` 后）：`test_photo_inbox.py`、`test_pool_ui_flow.py`、
  `test_board_ui.py`、`test_audit_review.py`、`test_lan_fridge_voice_angles.py`、`test_cro_v4.py`
  —— **69 passed**（含真 ego-browser 打开 LAN 上传页并走完新页面两步上传）。
- 全量（同一 rebase 后工作树）：`pytest -q` → **1114 passed, 13 skipped, 9 failed**；9 个失败均为
  本机环境前置（子进程缺 PyYAML、`/Users/mm-j/code/ai` SenseVoice/VoxCPM 模型缺失、
  `verify_env dev` 缺本地栈），与改动无关，无新增 UI/上传相关失败。
- 真实浏览器（ego-browser，390×844 mobile viewport）：
  - 首屏：三步条、拍摄卡、禁用上传按钮、友好状态「已收到 1 张，等板子收图」、历史行正常；
  - 选图：预览出现、步骤 2 高亮、`#b` 可点、提示「已选好照片，点「上传照片」」；
  - 上传后：`#msg = 上传成功，回板子点「收补图」`、完成卡显示、步骤 1/2 done + 3 on、
    状态卡更新「已收到 2 张，等板子收图」。
- 640×480 渲染快照（PIL 复刻 fake maix，仅用于几何/层级审计，不代表板端字库）：
  `01_patrol_danger`（主 CTA=我在这里）、`03_pool_page1` / `04_pool_page2`（无重叠、上页/下页）、
  `05_cook_timer`（计时 5:00）、`06_cook_timer_done`（计时到点）、`07_audit`（两行摘要）。
- **松果 CAM 真机验证（2026-12-21，maixcam2-943c / aarch64）**：
  - 从干净 worktree（commit `901d240`）执行 `scripts/deploy_qa.sh --apply`，同步到
    `/maixapp/kitchen-agent` 并注册 launcher 应用 `kitchen_agent`；
  - 重启板上 `kitchen.photo_inbox`（`--root /maixapp/kitchen-agent/data/photo_inbox --lan --port 8765 --token camai0defefa2`），
    设备本机 HTTP 返回 14201 字节，已确认包含 CRO v4 标记「拍冰箱 / 橱柜」「已传到板子」「技术计数」；
  - 用设备真实 `maix.image` + 板端字库渲染 640×480 截图（不占 VO）：
    食材池 9 样显示「食材池（9）」「1/2 页 · 点选去掉」+「上页 / 下页」可读无缺字，
    第 2 页显示「2/2 页」「胡萝卜」；做菜页显示「计时 5:00」药丸且不挤占步骤区。

## 残余风险与下一步

1. 手机补拍页未做客户端压缩：大图仍按原字节上传（12MB 上限），弱 Wi-Fi 下上传耗时可能长；
   若现场反馈慢，再加 canvas 压缩（需同步处理重复检测哈希口径）。
2. 状态卡在主流程中位于完成卡下方，首屏之外；如后续要减少成功后的滚动，可把状态压成一行徽标。
3. 板上 `kitchen_agent` 应用当前未常驻运行（仅在 launcher 启动后用新 UI）；真机交互式触控与
   语音链路需要在 launcher 打开应用后由用户路径再走一遍，本轮已用设备字库离屏渲染确认版式与字形。