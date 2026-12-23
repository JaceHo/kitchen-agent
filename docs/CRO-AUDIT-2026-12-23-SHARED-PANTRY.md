# CRO 审计 · 烹饪模式「上次 / 全局食材池」复用（2026-12-23）

## 结论（审计当时）

**改造前没有跨会话复用，也没有管理台↔板端共享。** 现场是三套各自独立的形态：

| 层 | 原实现 | 实际行为 |
|---|---|---|
| 管理台「家里的食材本」 | `kitchen/console.py` 自己的 `_read_pantry/_write_pantry` → `data/pantry.json` | 只有管理台 CRUD；板端从不读也不写这份文件 |
| 板端烹饪模式 | `KitchenUI.pool = IngredientPool()`，仅在内存 | 相机/手机补图/口述在当次进程内合并；`resume.json` 只在「正在做菜」时带 pool 快照，空闲重启即从空池开始 |
| 手机补图 `/capture` | 上传只写 `data/photo_inbox` | 板端点「收补图」后 VLM 识别并入内存池；不落 `pantry.json`，管理台食材本看不到 |
| 口述增删 | 改内存 `pool` / `excluded` | 只有做菜快照可能间接保存，全局本无回写；重启/下一轮不记得 |
| 语音 / 问 AI 上下文 | 读当前内存 `pool.active_names()` | 只覆盖当次识别/口述，不包含管理台维护的家里食材 |

结论：有**当次会话池 + 做菜续做快照**，没有「上次/全局食材池」；管理台 editor、手机补图、口述三处对食材池是断开的。

## 本次改动

**单一共享真源：`data_dir/pantry.json`（与 `events.jsonl`/`audit.jsonl` 同目录）。**

1. **新增 `kitchen/pantry_store.py`**
   - 管理台与板端共用：`load / payload / add_items / remove_item / update_note`；
   - 原子写（同目录临时文件 + fsync + `os.replace`），跨进程 `flock` + 进程内线程锁，避免 8770 管理台与板端两个进程同时改丢数据；
   - 复用 `cooking.merge_inventory` 做别名归一与去重（番茄→西红柿），未知食材保留，损坏/半写 JSON 降级为空不崩；
   - 每条保留来源并可叠加：`manual / pool / photo / phone / voice / camera / board`。

2. **管理台改为委托共享 store（`kitchen/console.py`）**
   - `pantry_payload/pantry_add/pantry_remove/pantry_update` 继续同接口同 schema，底层改走 `pantry_store`；
   - 来源标签补全 `随口说 / 相机识别 / 设备确认`；页面文案说明与烹饪模式共用；
   - 管理台刷新即可看到板端写入的手机/口述/相机来源食材。

3. **板端烹饪模式真正复用全局食材本（`kitchen/board_ui.py`）**
   - `run_ui_loop` 由 `log_path` 同目录解析 `pantry.json`（支持 `pantry_path` 显式覆盖）；启动载入（空池时），同步函数只在「未推荐、未做菜、未确认」的新一轮核对态替换池，不打断做菜步骤；
   - 点击「烹饪」Tab 或语音进入/回到烹饪模式时同步最新 `pantry.json`（管理台刚改的食材能被带到确认页）；
   - 相机识别 / 手机补图 `收补图` / 口述「还有…」：`add_ingredients` 合并后立即回写共享本并累加来源；
   - 确认页点掉/口述「没有…」：`toggle_pool_item` 从共享本移除；点恢复时按原来源加回；已被用户去掉的条目不会被后续相机/手机/口述识别静默重新激活；
   - 启动载入事件 `pantry_loaded`、进入同步变化事件 `pantry_synced` 写 `ui_events.jsonl`，可复盘。

4. **手机补图链路保持设备端识别，但结果落共享本**
   - `/capture` 职责不变：只上传到 `photo_inbox`，不写决策；
   - 板端 `收补图` 识别完成后按 `source=phone` 并入池并回写 `pantry.json`；管理台历史/食材本都能看到，下一轮烹饪继续复用。

5. **确认门与续做提示不变**
   - 仍然必须「确认看推荐」后才出菜谱；确认页 chips 仍可去掉/恢复；
   - 续做提示（如「约1天前…先确认」）优先于食材本同步提示显示，共享食材本仍保留在池里可核对。

## 验证

- 新增 `tests/test_shared_pantry_pool.py`（4 项）：
  - store 原子写/别名归一/来源叠加/备注/移除/坏 JSON 恢复；
  - 管理台添加 → 板端启动载入并显示数量 → 下次语音「还有土豆」回写 `voice`、管理台可见且不丢备注 → 语音「没有鸡蛋」移除、下一轮不再带回；
  - 手机补图收下识别 → `source=phone` 写共享本 → 下次启动复用；
  - 板端运行中管理台新增食材 → 点烹饪 Tab 触发 `pantry_synced` 并载入。
- 核心回归：`test_shared_pantry_pool.py + test_pool_ui_flow.py + test_unified_console_cro.py + test_photo_inbox.py + test_board_ui.py` → **69 passed**。
- 全量：`python3.12 -m pytest -q tests/` → **1892 passed, 53 skipped**（含真实模型 e2e 按环境跳过；一例续做提示与共享食材本状态冲突已修复）。
- `python3.12 scripts/claims_lint.py` → **PASS (19 files, 0 violations)**。
- 本地起真实管理台 HTTP 验证（`scripts/console.py --port 8798 --data-dir /tmp/zaoling_shared_verify`）：
  - 管理台 `POST /api/pantry/items {"names":"番茄、鸡蛋","source":"manual","note":"家里"}` → 归一并写入 `西红柿/鸡蛋`；
  - 直接以板端同一路径调用 `pantry_store.add_items(..., ["土豆"], source="voice")`；
  - 再 `GET /api/pantry` 返回 3 项，其中 `土豆.source == "voice"`、`sources == ["manual","voice"]`，证明两进程共读同一份文件。

## 已知边界

- 同步时机：板端**启动、点烹饪 Tab、语音进入/回到烹饪**时拉最新共享本；管理台编辑发生在板端已经停在确认页且未重新进入时，不会实时推送刷新（避免做菜/核对中画面被外部改动打断）。
- 板端「去掉食材」语义为从共享全局本移除（用于误识别/已用完）；若只是今天不想用、但家里仍有库存，可在管理台重新加入，或后续再拆「暂不用但不删除」状态。
- 管理台不直接做 VLM 识别：手机补图是 `上传收件箱 → 板端点收补图识别 → 写共享本`；板端离线时管理台只能看到待收照片，看不到识别结果。
- 本次改动已通过本地全量测试；板端已通过部署脚本同步，核心文件哈希与本地一致。

## 追加修复：接力窗内环境噪声静默（2026-12-23）

- 现象：烹饪第 1 步时，环境噪声在 30 秒语音接力窗内反复触发「听不懂，我先不猜了…」播报，且未知修复会续开接力窗形成循环。
- 根因：`_handle_recipe_voice` 把 `manual or window_active` 都当作可修复输入，`allow_unknown_repair` 在噪声上生效；未知结果仍返回 `cook`，外层再次打开接力窗。
- 修复（`kitchen/board_ui.py`）：仅手动按钮/显式唤醒才允许未知修复；环境噪声 unknown 静默忽略；未知结果返回 `unknown`，`_drain_voice_queue` / `_handle_manual_text` 不再续开接力窗。
- 测试：`tests/test_recipe_voice_sota_p0_p1.py` 新增 2 项（22 passed）；全量 **1892 passed, 53 skipped**；`claims_lint` PASS（19 files, 0 violations）。
- 板端运行验证：重启后新 App 启动完成，日志出现「首帧预览已就绪（1015ms）」「常驻语音模型已就绪」「常驻模式语音监听 已启动」；`ui_events.jsonl` 写入 `pantry_loaded count=10 source=startup`，随后无环境噪声触发的 `voice_cook_cmd` 事件。