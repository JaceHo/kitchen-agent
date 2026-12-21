# 巡检 / 菜谱复盘审计（audit log + 证据图 + 报告）

日期：2026-12-21 · 边端 640×480 触屏（松果CAM / MaixCAM2）

## 目标

巡检与菜谱（食材池 pooled → 选菜 selected → 做菜 cooked）此前只有 `events.jsonl`
的巡检判定 / `ui_events.jsonl` 的 CRO 埋点，用户事后无法在设备上回看「当时看到什么、
做了什么、做得对不对」。本改造把三类菜谱事件与巡检事件统一进一条带照片证据的复盘审计：

1. **看得见**：设备顶栏多一个「记录」Tab，左侧大图看证据照片，右侧时间线看事件；
2. **查得清**：每条事件有类型（巡检 / 食材池 / 选菜 / 做菜）、时间、标题、摘要、元数据；
3. **证得实**：照片按内容 sha256 归档到 `audit_photos/`，事件正文按前一条 hash 串链；
4. **带得走**：`scripts/audit_report.py` 生成 Markdown 或单文件自包含 HTML 报告
   （照片内嵌 base64，可直接发手机/电脑浏览器查看）。

## 数据层：`kitchen/audit_log.py`

默认路径：与 `events.jsonl` 同目录的 `audit.jsonl`；照片归档目录同级的 `audit_photos/`。
`run_ui_loop(..., log_path=...)` 会自动绑定，无需额外开关。

每条记录字段：

| 字段 | 说明 |
| --- | --- |
| `ts` | 事件时间戳（秒，3 位小数） |
| `kind` | `patrol` \| `pool` \| `select` \| `cook` |
| `action` | 具体动作（见下表） |
| `title` / `summary` | 边端时间线与摘要条直接展示 |
| `photo` | 相对路径 `audit_photos/<sha16>.<ext>`；无照片时为空串 |
| `photo_sha256` | 原图内容哈希，用于复核归档图是否被替换 |
| `meta` | 结构化元数据（食材、来源、风险、菜名、步骤序号等） |
| `prev_hash` / `hash` | 前一条 hash + 本条正文（不含两 hash 字段）的 sha256 链 |

策略：
- 照片**先复制归档再写记录**，避免实时台面帧在下一帧被覆盖后证据丢失；
- 同一张图（同内容哈希）只存一份；无相机帧时菜谱事件用当前界面快照兜底，
  归档后删除临时快照；照片源不存在时**留空、不伪造**；
- `fcntl.flock` 串行追加，进程/线程安全；
- `verify_audit_chain()` 检测正文篡改、断行、坏 JSON；`verify_photos()` 检测照片
  缺失与哈希不一致。注意：哈希链能发现中间篡改，但**无法单独发现整段尾部被整条删除**
  （需要把最后一条 hash 外锚到别处；当前未做外锚，报告会如实展示链状态）。

### 事件清单（主循环接入点）

| kind | action | 触发 |
| --- | --- | --- |
| `patrol` | `round` | 巡检轮次完成（risk / summary / abnormal / 每目标 detail + 当轮实拍帧） |
| `patrol` | `failed` | 巡检异常失败（错误摘要 + 当轮帧） |
| `patrol` | `ack` / `mode_toggle` | 点「我在这里」/ 切换在家·离家 |
| `pool` | `add` | 相机识别入池 / 口述入池 / 手机补图并入（`meta.source` 区分 camera/voice/phone） |
| `pool` | `toggle` / `edit` / `confirm` | 点名去掉或恢复食材 / 点「改食材」/ 点「确认看推荐」 |
| `select` | `recommend` / `recommend_failed` | 推荐成功（菜名列表）或失败（错误类型） |
| `select` | `switch_dish` | 点「换一道」 |
| `select` | `mode_switch` | 语音口令切到菜谱模式（切到巡检记为 `patrol`） |
| `cook` | `start` / `step` / `done` / `restart` / `repeat` | 开始教学 / 下一步 / 做到完成 / 完成后再做一遍 / 重做当前步 |
| `cook` | `step` / `done`（`meta.via=voice`） | 做菜语音口令推进或完成（防抖重复不记） |

## 边端交互与 UI：`kitchen/board_ui.py`

### 顶栏三 Tab（条件显示）

- 绑定审计日志（`ui.audit_path` 存在，主循环默认会有）时：`巡检`(54px) / `菜谱`(54px) /
  `记录`(54px) 三 Tab，热区 54×44 ≥44px；未绑定审计的独立 UI 仍保持旧两 Tab 84px 布局，
  不让旧测试/旧调用方布局漂移。
- 记录页是只读复盘页：隐藏 `语音` 与 `问AI` 按钮，防误触；`退出` 仍可用。
- 语音口令仍可切回巡检/菜谱（`_apply_voice_mode` 不限制当前页）。

### 记录页布局（640×480）

```
┌────────────────────────────────────────────────────────────┐
│ 复盘回看             [语音][巡检][菜谱][记录]      [退出] │ 顶栏 42px
├───────────────────────────────────┬────────────────────────┤
│                                   │ 全部 · 1/4   链 OK·12  │
│   证据照片主视图 368×276（4:3）   │ ┌────┬────┬────┬────┐ │
│   [类型徽标]         [时间戳]      │ │缩略│时间│类型│标题│ │ ×4 行
│                                   │ └────┴────┴────┴────┘ │ 每行 52px
│   无照片：诚实占位「该事件没有     │  缩略图 44×44           │
│   照片证据」                       │                        │
├───────────────────────────────────┴────────────────────────┤
│ 选中事件摘要：标题 · 摘要                                   │ 40px
├──────────────────┬──────────────────┬──────────────────────┤
│      更早        │    筛选：全部    │        较新          │ 74px
└──────────────────┴──────────────────┴──────────────────────┘
```

- 主图与菜谱页共用 `_recipe_columns` 主从几何（左 368×276，右 228px 窄栏）；
  主图左上叠加类型徽标（巡检额外带风险颜色），右上叠时间戳；
- 右侧时间线最新在前，一屏 4 行，每行：44×44 缩略图 + 时间 + 类型色标 + 标题
  （选中行高亮边框/亮字）；行热区高 52px，可直接点任意行跳选；
- 顶部显示当前筛选与位置 `全部 · 2/4`，右侧显示 `链 OK·N` 或红色 `链断@行号`；
- 底部三键：「更早」（+1）/「筛选」（循环 全部→巡检→菜谱，重置到最新）/「较新」（-1）；
  到边界按钮变灰并显示「已最早」/「已最新」；
- 空态：主图占位「还没有复盘记录」，右栏引导「完成一次巡检或做菜后，这里会留下带照片的事件。」
- 选中保持：正在记录页看旧条目时，新事件落盘后保持当前选中；不在记录页时，
  每次 `reload_audit()` 都让下次进入落在最新一条。

### UI 状态/方法（便于测试与后续扩展）

`audit_path / audit_entries（最新在前）/ audit_chain / audit_filter / audit_idx`
`set_audit_store(path) / reload_audit() / audit_filtered() / audit_selected() /
audit_step(delta) / audit_cycle_filter() / audit_select(idx) / audit_photo_file() /
audit_row_rects()`

触摸 action：`tab_audit` / `audit_prev` / `audit_next` / `audit_filter` / `audit_row:<筛选下标>`。

## 报告：`scripts/audit_report.py`

```bash
# 默认生成同目录单文件 HTML（照片 base64 内嵌，手机/电脑可直接打开）
python3 scripts/audit_report.py --audit data/audit.jsonl

# 指定 Markdown（照片用相对路径引用 audit_photos/）
python3 scripts/audit_report.py --audit data/audit.jsonl --out data/audit_report.md

# 只导出最近 50 条
python3 scripts/audit_report.py --audit data/audit.jsonl --out data/audit_report.html --limit 50
```

- 概览：事件总数、四类计数、哈希链状态、照片校验通过/缺失/不一致数量；
- 时间线卡片：时间、类型徽标、标题、摘要、照片（HTML 内嵌 data URI）、元数据；
- 完整性有问题时报告顶部高亮告警，CLI 退出码 `1`；正常 `0`；
- 空日志也能生成（提示「还没有复盘记录」）。

## 测试：`tests/test_audit_review.py`（6 例）

1. `test_audit_log_chain_archives_photos_and_detects_tamper`
   —— 同图去重归档、链校验、照片篡改/缺失、正文篡改断点、无照片诚实留空；
2. `test_audit_page_layout_tabs_and_interactions`
   —— 三 Tab 几何不重叠、记录页主图 368×276、底栏三键 74px、4 行时间线热区、
   行点击/翻页边界钳制/筛选循环、无语音按钮、看旧条目时新事件不跳走；
3. `test_audit_empty_state_no_photo_and_broken_chain_notice`
   —— 空态、无照片占位不绘图、链断裂提示不崩；
4. `test_recipe_loop_audit_full_journey_with_photos`
   —— 真实主循环驱动口述入池 → 点掉/恢复小葱 → 确认 → 推荐 → 开始做 → 下一步 →
   完成 → 换一道，全部落审计且每条带归档照片（两种台面帧分别归档）；
5. `test_patrol_round_audit_and_ui_review_flow`
   —— 真实巡检轮次落审计（风险/detail/实拍帧），完成后点「记录」Tab 能看到并选中该条；
6. `test_audit_report_markdown_html_and_cli_exit_codes`
   —— Markdown / 单文件 HTML（内嵌照片）/ CLI 0 退出码 / 篡改后告警 + 1 退出码 / 空日志。

本地运行（本机 MM-J Mac mini，系统 Python 3.9）：

```bash
PYTHONPATH=/tmp/ka-deps39 /usr/bin/python3 -m pytest tests/test_audit_review.py -q
```

## 验证记录（2026-12-21）

- `tests/test_audit_review.py`：6 passed；
- 相关回归：`test_board_ui.py`、`test_pool_ui_flow.py`、`test_ui_voice_omni_angles.py`、
  `test_usecase_matrix.py`、`test_lan_fridge_voice_angles.py`：97 passed；
- 说明：本机系统 Python 3.9 无法收集既有 `tests/test_feast_gaps.py`（其注解用了
  `list[dict] | None` 运行期求值，需 Python 3.10+）；与本次改动无关。