# CRO 审计 · 手机补拍站 v6（大图自动压缩 + 处理中反馈 + 拍摄指引）

> 范围：`kitchen/photo_inbox.py::UPLOAD_PAGE`（手机/桌面补拍站）
> 边端 UI 沿用 `edge-camera-first-v5`，本轮不改 640×480 布局

## 转化阻力与修复

| # | 用户阻力 | v5 行为 | v6 修复 | 预期收益 |
|---|----------|---------|---------|----------|
| P1 | 手机照片大、局域网上传慢，>12MB 直接被拦 | 原图整包 POST；超过 12MB 只提示换图/重拍 | 选图后若 >2.5MB，浏览器用 canvas 等比缩到最长边 1600px、JPEG 0.82（白底铺底），确认变小后替换待上传 File；压缩失败才回落到 12MB 拦截 | 7MB 级照片压到约 0.9MB，上传更快、成功卡更早出现，且不再因体积误拒 |
| P2 | 选图后/上传中按钮无变化，用户不确定是否点上 | 按钮一直写「上传照片」，只禁用 | 选图后「处理中… / 正在压缩大图」；上传中按钮变「上传中…」；失败变「重新上传」 | 每一步都有状态反馈，降低重复点按与中途退出 |
| P3 | 用户不知道怎样拍才能被识别 | 仅「拍冰箱或橱柜内腔」 | 增加一行拍摄指引：`冰箱开门拍整层；橱柜拉开门拍一层，避开反光和手指。` | 提高一次识别成功率，减少补拍往返 |

契约保持：`#f/#b/#msg`、`TOKEN`、`/upload?name=`、`arrayBuffer`、`/status`、`/history`、`/photo/`、三步条、完成卡、历史列表安全渲染、超时 AbortController 均保留。

## 真实验证（MM-J，ego-browser 本机 LAN）

- 本地起 `PhotoInbox`（`127.0.0.1:8799`，token `tokv6`），用 3000×2000 噪声 JPEG **6.7MB（7,041,618 B）** 通过 `setInputFiles("#f")` 选图。
- 页面显示：`已优化 857 KB（原 6.7 MB）· 待上传`，按钮可用，步骤条第 2 步高亮。
- 点击上传后：`上传成功，回板子点「收补图」`；完成卡显示下一步；按钮隐藏。
- 服务端落盘：`inbox/216970f1891c827e_cro6_big.jpg`，**877,609 B、1600×1067、JPEG**，`/status` 返回 `pending:1, received:1`。
- 截图：`/tmp/cro6_compressed.png`（本机临时验证产物，未入 git）。

## 自动化回归

- 新增 `tests/test_cro_v6.py` 1 例：压缩阈值/1600px/JPEG 0.82、优先上传压缩件、pickSeq 防竞态、处理中/重试文案、拍摄指引与 12MB 兜底。
- 回归：`tests/test_cro_v6.py tests/test_cro_v4.py tests/test_cro_v5.py tests/test_photo_inbox.py tests/test_board_ui.py tests/test_lan_fridge_voice_angles.py tests/test_current_hardware_angles.py` → **59 passed, 6 skipped**（跳过项为本机真硬件回环前置）。

## 残余风险

- 压缩用浏览器 `canvas.toBlob`；极旧浏览器或 HEIC 解码失败时自动回落原图逻辑，>12MB 仍会被 12MB 上限拦截并给出重拍提示。
- 边端布局本轮未改；真机部署后需重启板上 `kitchen.photo_inbox` 进程，新上传页才生效。
