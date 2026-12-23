# 赛事与设备环境审计 · 2026-12-20

> 历史快照：本文件保留 2026-12-20 现场盘点。2026-12-23 已把 Mac dev VLM 升级为 MiniCPM-V 4.7-1B、确认松果CAM 已在最新 MaixPy 4.12.6 系统，详见 `docs/MODEL-UPGRADE-AUDIT-2026-12-23.md`。

> 触发：附件《松果CAM_尺寸与原厂三维结构资料》+ pconline 报道
> `https://www.pconline.com.cn/ai/2187/21877572.html`。
> 本文件把「官方一手来源」与二手报道分开，并给出当前 Mac 模仿环境的能力边界。

## 1. 一手来源核对（按可信度排序）

| 来源 | 用途 | 核对结论 |
|---|---|---|
| OpenBMB 知识库《MiniCPM 火种计划 S2 · 智能硬件赛道项目招募》 https://openbmb.cn/docs/community/minicpm-spark-program-hardware | 赛制/时间/验收/提交入口 | **规则权威页**。周期 2026.12.11–2027.1.15；最后寄板 2027.1.8；借用期签收次日起 14 个自然日；初审 2 个工作日；不设前置报名，投稿即参赛；硬件申请与作品提交是两个不同飞书表单 |
| 松果 CAM 产品页 https://openbmb.cn/spark-program/pineacam | 产品介绍/案例 | 产品描述一致；但**奖项区仍是旧版**（写 Mac mini M6/大疆 Pocket 4 Pro/ROG 键盘），与知识库页当前奖项（Mac mini M6、雷鸟 iO 眼镜、Looki L1、CamThink NE302 + 30 份常规权益）不一致——以知识库页为准 |
| 松果 CAM 开发文档（社区维护，非官方仓库） https://github.com/TheNight-Watch/pineacam-docs | 上手/绑定/API/CPM Harness/板端约定 | 与官方页面细节一致，写清了扫码绑定、个人 Key 与设备凭证的区别、O5 Harness 配置、自定义 HTTP/MCP 工具、摄像头 `close()`、busy 锁、设备独占、内存紧、NPU 3.2 TOPS 等；仍属二手汇编，实机以板上为准 |
| MAP 平台 https://platform.modelbest.cn/ （文档 `/console/docs`） | 模型 API | Base URL `https://api.modelbest.cn/v1`；`Authorization: Bearer <API Key>`；OpenAI 兼容；新用户注册送 100 积分；当前价格页 MiniCPM-V-4.7-1B / 35B-A3B 限时免费。模型 ID 以 `GET /v1/models` 为准 |
| pconline 报道（2026-12-18） | 二手传播稿 | 核心事实与官方一致；「点我报名」链接实为**松果 CAM 硬件申请表**，不是参赛前置报名——官方明确「不设前置报名，以提交作品为准」，别把硬件申请当成报名 |
| Sipeed MaixCAM2 硬件页 https://wiki.sipeed.com/hardware/zh/maixcam/maixcam2.html | 设备规格 | 与附件说明交叉核对通过（见 §2） |

## 2. 设备描述审计（附件 vs 官方）

- 附件 `MaixCAM2_3.0.step` sha256 = `cc9149d3dc8f07e251276ecf51ef8121c129051dcfc557045478729745a820f2`，与
  `~/cowork/scratch/pinecam-spark/hardware/MaixCAM2_3.0.step` 逐字节相同（本地归档副本，未改动）。
- 尺寸：Sipeed 官方同页出现两处口径——「外壳尺寸 **66.5×50×21.2 mm（不包括镜头）**」与「外壳 65×49×20 mm + 1/4 英寸标准螺纹固定孔」。附件采用前者并明确注明，处理正确。
- STEP 是 MaixCAM2 原厂装配参考（含配件/多部件，包围盒远大于机身），**不是松果 CAM 生产签核图**；镜头凸出、按键、USB-C/TF/PMOD 开孔、1/4" 螺纹实际位置需实机复测（`docs/MOUNTING.md` 已按此口径）。
- 硬件（Sipeed 页）：AX630C（2×A53 1.2GHz Linux + RISC-V E907）、NPU 12.8 TOPS@INT4 / 3.2 TOPS@INT8、1GB/4GB LPDDR4（松果 CAM 变体以实机 `free -m` 为准）、32GB eMMC、2.4" 640×480 触摸屏、双麦、Wi-Fi 6 + BLE 5.4、Ubuntu + MaixPy 4.12.6。
- 松果 CAM 软件约束（开发文档）：扫码绑定设备凭证供预装应用/O5 Harness 用；**自己写的脚本直连 MAP 必须用个人 API Key**；摄像头拍完先 `close()` 再请求模型；使用相机/麦克风/模型会话期间写 `/maixapp/modelbest/run/busy`，结束删除；摄像头/麦克风/扬声器设备独占；`/maixapp/modelbest/` 除 `run/busy` 外不要动。

## 3. 当前 dev 环境能模仿到什么程度

本机：Apple M4 Pro / 24GB，`llama.cpp :8081` 在跑 `MiniCPM-V-4_6-Q4_K_M.gguf`（实测 HTTP 200）。

| 维度 | dev 现状 | 能模仿？ |
|---|---|---|
| 业务状态机/时序/证据链/菜谱/交互 | 458 单测与 6 条旅程全本地可复跑（`scripts/dev_setup.sh --full` 一键） | ✅ 高保真（逻辑等价） |
| 视觉判定链路（帧→模型→JSON→动作） | 本地 MiniCPM-V-4.6 Q4；夹具帧 + `≤800px` 压缩 + 语言/格式漂移容错 | ✅ 流程等价；⚠️ 模型版本/精度/延迟不等价于 MAP 的 4.7-1B/35B-A3B |
| MAP 鉴权/端点/失败降级 | 本轮已支持 Bearer、base/完整端点归一、`/v1/models` 验权；失败降级 unknown | ✅ 可对 mock/真实 MAP 验证；⚠️ 配额、限流、真实网络抖动需上线后测 |
| 摄像头 AX_POOL 纪律/设备独占/busy 锁 | 无真机驱动，只有抽象接口与 unit stub | ❌ 无法真模仿（只能接口级 mock） |
| 2.4" 触摸屏/双麦/喇叭/AEC/回声 | console sink；无 UI 与音频硬件 | ❌ 实机联调必须做 |
| 算力/内存/存储/NPU | Mac 24GB，无 NPU 限制 | ❌ 不能代表 1GB/4GB + A53 的真实余量与帧率 |
| CPM Harness / MiniCPM-o 5 实时全双工 / 自定义工具 / MCP | 本仓未运行 Harness，无 o5 实时会话 | ❌ 只能用 fake 工具/接口测试，不能证明 o5 体验 |
| Wi-Fi/OTA/NTP/断电/重启恢复 | 快照恢复/半写容错有单测 | ⚠️ 部分逻辑可测，物理时序不可测 |

**结论**：dev 可以作为「逻辑与接口最大可靠模仿」——现在应把 MAP 个人 Key、Bearer 鉴权、模型 ID、失败降级、证据链全部在 Mac 上锁死；**不能**把 dev 跑绿当成板端验收。板到后必须按 `docs/DEPLOY.md` 过 preflight，并回填 `docs/EVAL.md` 的板上延迟/成功率/内存表；CPM Harness/o5 语音与自定义工具必须实机验证（必要时用 PicoClaw 兜底）。

## 4. MAP 平台配置（项目侧已就绪，只差个人 Key）

项目代码已支持（本轮新增）：
- `MAP_API_KEY`（优先）或 `MODELBEST_API_KEY`（官方文档变量名）→ 自动加 `Authorization: Bearer <key>`；
- `MAP_API_BASE` 可填 `https://api.modelbest.cn/v1`（官方 base）或完整 `/v1/chat/completions`，代码自行归一；
- `scripts/verify_env.py qa` 在同时有 base+key 时真实请求 `GET /v1/models` 验权，缺 Key 时诚实 SKIP。

开通步骤（需要用户本人手机验证码，agent 不代收验证码/不猜个人资料）：
1. 打开 https://platform.modelbest.cn/ 登录/注册（手机号 + 6 位验证码，或邮箱但需绑定手机号）；新用户送 100 积分。
2. 控制台 →「API Keys」→ 创建个人 API Key（设备扫码绑定得到的设备凭证**不能**给脚本直连用）。
3. 只在本机环境变量里保存（不要贴进对话/不要提交仓库）：
   ```bash
   export MAP_API_BASE="https://api.modelbest.cn/v1"
   export MAP_MODEL="MiniCPM-V-4.7-1B"   # 或 MiniCPM-V-4.7-35B-A3B，以 /v1/models 返回为准
   export MAP_API_KEY="<个人 API Key>"
   KITCHEN_ENV=qa python3 scripts/verify_env.py qa
   ```
4. 板端另需扫码绑定设备（预装应用/O5 Harness 用设备凭证）；除非要用个人 Key 覆盖前台，不要在 `/root/o5_config.json` 里混填个人 Key。

### 落地状态（2026-12-20）

- MAP 账号已注册/登录（控制台默认 Key 已创建），个人 API Key 仅存本机 `~/.config/zaoling/map.env`（目录 700、文件 600，仓库外）；`MAP_MODEL=MiniCPM-V-4.7-1B`。
- `GET /v1/models` 实测返回 10 个模型：`MiniCPM-V-4.7-1B`、`MiniCPM-V-4.7-35B-A3B`、`MiniCPM-o-4.5-Realtime`、`minicpm-o5-realtime`、`MiniCPM5-15B-A2.5B`、`MiniCPM5-2B`、`MiniCPM5-1B`、`MiniCPM-OCR-1.0`、`MiniCPM-OCR-Jev`、`VoxCPM2`。
- `KITCHEN_ENV=qa python3 scripts/verify_env.py qa`：除板端 SSH（设备在途）SKIP 外全部 PASS，包含 `/v1/models` 验权。
- 真实视觉冒烟：`vision.analyze_image(tests/fixtures/ingredients1.jpg)` 走 `MiniCPM-V-4.7-1B` 用时约 1.5s，返回结构化 JSON（`scene=食材摆放`，`normal=true`）。使用方式：`source ~/.config/zaoling/map.env && KITCHEN_ENV=qa ...`。