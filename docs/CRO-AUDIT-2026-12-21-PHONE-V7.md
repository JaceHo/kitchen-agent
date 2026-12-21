# CRO 审计 · 手机补拍站 v7（待收状态不再误报 + 待收缩略图）

> 范围：`kitchen/photo_inbox.py`（状态 JSON + 手机补拍站状态卡）
> 边端 UI 保持 `edge-camera-first-v5`；本轮不改 640×480 布局

## 发现的问题（真实状态机 bug）

- `PhotoInbox.stats()["pending"]` 的既有语义是「收件箱里的图片文件数」，`collect()` 消费后原图仍留档在 `inbox/`（供历史回看），所以 `pending` 永远是 1。
- 手机页 `loadStatus()` 直接拿 `j.pending` 判断状态，导致板子已经点「收补图」并入盘点后，手机仍一直显示「已收到 N 张，等板子收图」，与历史列表「已并入」自相矛盾，用户会重复补拍或以为板子没收到。

## v7 修复

| # | 问题 | 修复 |
|---|------|------|
| S1 | 手机无法区分「等板子收图」与「已并入」 | `/status` 新增 `waiting`（按内容哈希排除已消费的真实待收数）与 `waiting_rows`；手机端优先用 `waiting`（兼容旧服务的 `pending` 回落） |
| S2 | 收到多张时不知道哪几张到了 | 状态卡新增 `waitWrap / waitRows`：横向展示待收照片缩略图（走 `/photo/` + token，点图复用大图查看器），板子收图后自动隐藏 |
| 契约 | `stats()["pending"]` 被 selftest / 网络计数依赖 | 保持 `pending` 原语义不动，只新增字段；`/status` 旧字段完整保留 |

## 真实验证（MM-J，ego-browser 本机 LAN）

- 起本地 `PhotoInbox`（`127.0.0.1:8798`，token `tokv7`），选图上传 320×240 PNG。
- 上传后：状态卡显示 `已收到 1 张，等板子收图`、徽标 `待收 1 张`、`waitWrap=block`、缩略图 1 张且 src 带 token。
- 模拟板子执行 `PhotoInbox.collect()` 后页面刷新状态：`已并入盘点 1 张`、徽标 `已同步`、`waitWrap=none`、待收缩略图 0 张、历史列表 1 条。
- 截图：`/tmp/cro7_waiting.png`、`/tmp/cro7_merged.png`（本机临时验证产物，未入 git）。

## 自动化回归

- 新增 `tests/test_cro_v7.py` 2 例：`collect()` 前后 `waiting/waiting_rows` 变化且保留 `pending` 契约；页面使用 `waiting` 与待收缩略图钩子。
- 回归：`tests/test_cro_v7.py tests/test_cro_v6.py tests/test_cro_v4.py tests/test_cro_v5.py tests/test_photo_inbox.py tests/test_lan_fridge_voice_angles.py` → **27 passed**。

## 残余风险

- `waiting_items()` 每次 `/status` 会扫描并哈希收件箱内所有历史图片，图片很多时会有少量 IO；已按 200 条上限截断状态计数，后续可改为按事件账本索引。
- 边端布局本轮未改；部署后需重启板上 `kitchen.photo_inbox` 进程。
