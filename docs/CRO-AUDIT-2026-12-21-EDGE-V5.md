# CRO 审计 · 边端 640×480 v5（单一主 CTA 彻底收口）

> 布局版本：`edge-camera-first-v5`（`kitchen/board_ui.py::LAYOUT_VERSION`）
> 范围：巡检页 / 菜谱首页 & 推荐页 / 记录页 + 手机补拍站回归
> 方法：真机板端字库离屏渲染（640×480，`maix.image`）逐态审图 + 单测

## v4 遗留问题与 v5 修复

| # | 页面/态 | v4 问题 | v5 修复 | 预期收益 |
|---|---------|---------|---------|----------|
| S1 | 巡检 · 正常/危险 | `切到离家` 为 `BLUE/BG` 实心亮蓝，和 `我在这里`/`立即巡检` 的绿色主 CTA 形成双高饱和按钮 | 两态都改为 `CARD_LIGHT/BLUE` 深底亮蓝字次级 | 视线只落在当前唯一主行动；降低湿手误触切离家 |
| S2 | 推荐态 | `换一道 1/2` 为 `BLUE/BG` 实心亮蓝，与 `开始教学` 绿色主 CTA 竞争 | 改为 `CARD_LIGHT/BLUE` 次级 | 单一主 CTA 为「开始教学」；换菜仍是可发现的次行动 |
| S3 | 菜谱空态右栏 | 正文用项目符号重复底部 `手机补图`、`随口说` 按钮，未说明识别后的确认门 | 改为 `把食材放到镜头下，自动识别。识别后先由你核对，再点「确认看推荐」。` | 建立「识别 → 核对 → 推荐」预期，减少误以为会自动直接出菜 |

保留：`手机补图` 仍是菜谱空态唯一绿色主 CTA；`随口说` 为深底亮蓝字次级；底部状态行继续提示「把食材放镜头下，会自动识别；也可手机补图或随口说」。

## 真机字库渲染验证（松果 CAM）

- 巡检危险态：`我在这里` 绿色主 CTA，`立即巡检` 深底、`切到离家` 深底亮蓝字。
- 菜谱空态：右栏三段文案完整可读、不溢出卡片；底部 `手机补图` 绿色唯一主 CTA。
- 推荐态：`开始教学` 绿色唯一主 CTA，`换一道 1/2` 深底亮蓝字，`改食材` 灰底。
- 截图（本机临时验证产物，未入 git）：`/tmp/cro5/cro5_patrol_danger.png`、`cro5_recipe_empty.png`、`cro5_recommend.png`、`cro5_audit.png`。

## 自动化回归

- 新增 `tests/test_cro_v5.py` 2 例：巡检正常/危险主 CTA 唯一性；空态确认门文案与推荐态主 CTA 唯一性。
- 更新 `tests/test_board_ui.py` 中 v3 推荐态断言：`换一道` 背景由 `BLUE` 改为 `CARD_LIGHT`。
- 回归范围：`tests/test_cro_v4.py tests/test_cro_v5.py tests/test_board_ui.py tests/test_photo_inbox.py tests/test_lan_fridge_voice_angles.py tests/test_voice_flow.py tests/test_ui_voice_omni_angles.py` → **79 passed**。

## 残余风险

- 真机显示 VO 仍被 launcher daemon 占用，版式用板端字库离屏渲染核验，未重新走触控/语音实机点击链路。
- 手机补拍页客户端仍未压缩原始大图（12MB 上限原字节上传）。
