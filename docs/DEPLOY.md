# 板端部署 preflight 清单（松果CAM · D0-D1 执行，2026-12-18 立）

## 0.3 灶灵一键部署（推荐；后端 + 前屏 App + 统一家庭站）

```bash
./scripts/deploy_zaoling.sh --apply                    # 可反复执行：每次替换为新版并重启服务/App
./scripts/deploy_zaoling.sh                            # dry-run，只打印将执行的动作
./scripts/deploy_zaoling.sh --apply --no-restart-app   # 只换代码与服务，不动正在跑的 App
```

一次 `--apply` 幂等完成 6 件事：
1. **后端**：rsync 仓库 → `/maixapp/zaoling`（排除 `data/`、`.git/`、缓存，不碰板端数据）；
2. **前屏 App**：rsync `board_app/` → `/maixapp/apps/kitchen_agent/`，并用 `gen_app_info.py` 注册 launcher；
3. **统一家庭站**：写入并启用 `zaoling-console.service`（systemd，`Restart=always`，端口 8770）；同一服务同时承载管理台 `/`、手机补拍 `/capture` 与 `/api/photo/*`，共用一套 `--token` 鉴权；自动停用/归档旧 8765 独立补拍服务并清理旧进程；
4. **App 重启**：重启 `launcher.service` → `maix.app.switch_app("kitchen_agent")` 拉起新版；
5. **App 进程检查**：轮询验证 launcher 拉起的是新版前屏 App；
6. **健康检查**：本机回环验证 `/api/dashboard`、`/api/photo/health`、`/capture`，打印统一入口 URL。

板端手机/电脑统一入口（实测）：
- 统一管理台：`http://192.168.31.186:8770/`
- 手机补拍独立页（同站点同服务、无独立 token）：`http://192.168.31.186:8770/capture`
- 旧 8765 独立补拍服务已退役；历史照片仍在 `/maixapp/zaoling/data/photo_inbox`，由统一站直接读写。

> 旧的 `./scripts/deploy_qa.sh --apply` 已改为委托本脚本（不再只同步仓库）。
> 从旧名升级也无需手工搬文件：`--apply` 会自动把板端 `/maixapp/kitchen-agent` 迁到 `/maixapp/zaoling`、`/root/.config/kitchen-agent` 迁到 `/root/.config/zaoling`，并停用/归档旧 `kitchen-console.service`、`kitchen-photo-inbox.service` 及 `zaoling-photo-inbox.service`。

> 来源：群内高频故障（相机占用/o5 权限 404/黑屏/首启报错/NTP 竞态）+ CPM Harness 文档 +
> 松伴 SongBan 被批评的「首装链路长」。板到后**先过本清单再跑第一条判定**。

## 1. 凭证与网络

- [ ] MAP 账号绑定：扫平台个人账户页二维码（api.modelbest.cn），体验额度到账；
- [ ] 个人 API Key：脚本直连 MAP 用个人 Key（`MAP_API_KEY` / `MODELBEST_API_KEY` 环境变量，不入库）；设备扫码凭证只给预装应用/O5 Harness；
- [ ] `/root/o5_config.json`：如用个人 Key 才写 `foreground.apiKey`；**不用时留空**
      （非空会覆盖扫码绑定的设备凭证，两套凭证不要混用）；
- [ ] 启动前**等网络与时间同步**（NTP）就绪再发起首个模型调用与首个事件——
      证据链时间戳依赖系统时钟，时钟未同步的批次不进正式 `events.jsonl`
      （群内已现「重启后首启报 code 1 / 重进恢复」的同类竞态）。

## 2. 设备独占（烧板子的高发区）

- [ ] 退出 MaixVision 与所有占用摄像头/麦克风/扬声器的应用（设备独占，含首页应用与 O5 Harness，
      同一时间只能一个程序用）；
- [ ] 相机纪律：**拍完先 `close()` 再请求模型**；未关闭就重新初始化会触发 `AX_POOL` 错，严重时重启；
- [ ] 忙碌标记：使用摄像头/麦克风/模型会话期间把进程号写入 `/maixapp/modelbest/run/busy`，
      结束后删除（否则 OTA 可能在演示中途升级）；
- [ ] `/maixapp/modelbest/` 除 `run/busy` 外不动；预装应用要改编请先复制成新应用。

## 3. 资源与环境自检

- [ ] 一条命令留证（先于首帧判定）：`python3 scripts/board_preflight.py --env-file ~/.config/zaoling/map.env --output data/board_evidence.json`（采集主机/内存/磁盘/时钟偏差/MAP 验权/busy 锁/runtime；`hostkind=board` 且无 FAIL 才算过）；
- [ ] 板上首帧数字：`python3 scripts/review_packet.py --live`（写 `data/map_latency.json` 并回填 `EVAL.md` 待真机补测表）；提交前最终闸门 `python3 scripts/review_packet.py --live --strict` 必须无 PENDING；
- [ ] `free -m`：Linux 可用内存紧（1GB 变体约 447MB 可见）——驻留进程只保留必要服务；
- [ ] `python3 -c "import maix..."` 或直接跑 `--selftest`（`./o5-harness-rs --headless --selftest`）做硬件自检；
- [ ] MAP Key 验权：`GET /v1/models` 应列出目标模型（缺 o5 = 内测授权/可见范围问题，找官方）；
- [ ] SSH：`root` / `sipeed~`（官方支持渠道口径），仅作调试通道。

## 4. 首次联调顺序（对应 DEMO-SCRIPT D1-D3）

1. 官方预装应用逐个点亮（确认额度/链路通）；
2. 再跑我们的采集-判定链（先静态帧，后连续帧）；
3. 最后接语音/推送 sink；
4. 每一步的输出与耗时回填 `EVAL.md`「待真机补测表」（条件随数字一起记）。

## 5. 回退方案

- Harness 不可用（无 o5 权限等）→ 板上跑 PicoClaw（Sipeed Go 智能体，文本向，MCP/定时任务）；
- 视觉判定始终走 API（MAP），断网时只保留本地状态机与屏幕告警，判定降级为 unknown 转人工。
- 巡检同一轮的同一帧只送一次 VLM（三目标共用判定，避免 3× MAP 调用）；瞬时断网/超时/5xx/429 做有界退避重试（默认 1 次），4xx 与坏 body 不重试。
- 板端预装 YOLO11 Pose 仅作本地「人在场」旁证（模型缺失/NPU 占用自动降级，不阻断巡检），灶台/水槽仍由云 VLM 判定；不并加载 SmolVLM/Qwen 本地大模型（官方 local_vlm/local_chat 需 4GB 内存版本并关 AI ISP，本板实测可见内存紧张）。
- TTS 告警按「文本+模型」持久缓存（`~/.cache/zaoling/tts`，默认 64 条有界、原子写、坏 WAV 丢弃重建）；合成失败/断网降级本地短提示音（仍失败才不记已执行）。

## 6. 板端适配层与 qa 部署（2026-12-20 松果CAM 实测）

设备连接：USB 口在主机侧枚举为虚拟网卡 `maixcam2`（macOS `en8`，板端 `usb1` = `10.8.161.1`），
不是串口；默认口令 `root` / `sipeed~`，已配公钥免密。

一键部署（**智能选路**：自动探测 USB `root@10.8.161.1`，不通则回落 WiFi JM301：
`root@maixcam2-943c.local`（mDNS）→ `root@192.168.31.186`（当前 DHCP）；
可用 `PINECAM_SSH=root@<ip>` 强制指定，`PINECAM_WIFI_SSH` 覆盖 WiFi 候选）：

```bash
./scripts/deploy_qa.sh            # dry-run（打印实际选中的主机与 [USB]/[WiFi]）
./scripts/deploy_qa.sh --apply    # 仓库 → /maixapp/zaoling；board_app → /maixapp/apps/kitchen_agent 并注册 app.info
```

SSH 别名同样智能：`ssh camai` / `ssh maixcam2` 经 `~/.ssh/camai-proxy.sh` 在连接时探测，
USB 在则走 USB，拔掉后自动走 WiFi JM301（`CAMAI_HOSTS="ip1 ip2"` 可改候选顺序）；`ssh camai-wifi` 可强制走 WiFi（mDNS）。

**统一控制入口**：`./scripts/camai_ctl.sh status|run|reboot|wait|deploy|web ...` 也强制 USB 优先（`10.8.161.1` → mDNS → WiFi），
不要在自动化脚本里用 `ProxyCommand=none root@192.168.31.186` 绕开 USB；板端 SSH/管理台异常时先 `./scripts/camai_ctl.sh status`，
若 SSH 仍可达用 `./scripts/camai_ctl.sh reboot` 远程重启，再 `./scripts/camai_ctl.sh wait`。

板端个人 Key（600，不入库）：

```bash
/root/.config/zaoling/map.env   # MAP_API_BASE / MAP_MODEL / MAP_API_KEY
                                # + FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_OPEN_ID（默认推送）
```

`zaoling-console.service` 通过 `Environment=KITCHEN_ENV=qa` 与
`EnvironmentFile=-/root/.config/zaoling/map.env` 读取同一份凭据；板端 App 也从该文件加载。
`env/qa.yaml` 的 `notify.channel: feishu` 是默认通道，`WX_CHANNEL` 可临时覆盖。

板端适配层（`kitchen/board.py`）实测口径：

- **相机**：`maix.camera.Camera(640,480,FMT_RGB888)`，刚开相机前 5 帧严重过曝（灰度均值 234）→
  预热 5 帧约 1.8s 后恢复正常（均值 135）；`capture()` 内部先 `cam.close()` 再写盘返回，
  避免 AX_POOL；全程写 `/maixapp/modelbest/run/busy`（只删自己的 pid）。
- **语音**：MAP `/v1/audio/speech`（`VoxCPM2`）SSE `speech.audio.delta` base64 拼 WAV；
  播放必须 `aplay -q -D plughw:0,1`（默认设备在板上报 `audio open error`）。
  `VoiceSink` 在 qa/prod 默认启用持久 TTS 缓存与本地提示音兜底（`KITCHEN_TTS_CACHE=off` /
  `KITCHEN_TTS_FALLBACK_BEEP=0` 可显式关闭）；`make_sinks` 无需改调用方。
- **屏幕**：`maix.display.Display()` + `image.Image.draw_string`，字体
  `/maixapp/share/font/SourceHanSansCN-Regular.otf`（同官方 MiniCPM-V 应用）。
  **launcher 运行中从 SSH 直跑会 `VO init failed`**（屏被 launcher 占）：经 launcher 启动
  灶灵（`kitchen_agent`）应用时正常；SSH 冒烟可加 `--no-screen`，或短暂 `systemctl stop launcher`
  验证后 `systemctl start launcher`（实测停/起正常，`SHOW: True`）。屏幕失败返回 `False`，
  不把 `screen_alert` 记为已执行。
- **推送**：默认 `feishu`（飞书自建应用机器人私聊，`FEISHU_APP_ID` + `FEISHU_APP_SECRET` + `FEISHU_OPEN_ID`）；
  回退通道 Server酱 `WX_SENDKEY` / WxPusher。当前通道凭据缺失或业务 code 非成功时 push sink 返回 `False`
  （不记为已执行）；管理台「通知与硬件 → 发送飞书测试」可实测同一投递链路。

板上冒烟（一轮单目标）：

```bash
KITCHEN_ENV=qa python3 scripts/board_run.py \
  --env-file /root/.config/zaoling/map.env \
  --rounds 1 --targets stove --no-push
```

App 入口：`/maixapp/apps/kitchen_agent/main.py` 由 launcher 启动后常驻巡检（默认 20s/轮，
状态存 `data/board_state.json`，报告写 `data/board_last_report.json`）。

### 6.1 触屏 UI（launcher 打开 灶灵 ZaoLing 后）

- 屏幕实测 **640×480 横屏**（`display.width()/height()`），界面用离屏 `image.Image` 画布
  渲染后 `disp.show(canvas)`：左实拍预览（4:3，最近一轮帧）、右上风险卡（风险/模式/摘要）、
  右下最新判定（`[OK]/[!] 目标：摘要`）、底部状态行、三个触摸按钮 + 右上「退出」。
- 触摸按钮（`touchscreen.TouchScreen().read()` 上升沿触发，防连点）：
  - **立即巡检**：`next_due=0` 立刻跑一轮（每轮只实拍 1 张，多目标复用，预热一次）
  - **切到离开厨房/在家**：切换 `mode` 并更新状态机（离开厨房/回家时序；旧口令「我出门了」兼容）
  - **我在这里**：`acknowledge()` 开 90s 确认窗
  - **退出**：退出应用返回 launcher
- 告警 sink 直接写 UI 红色告警条（`ui.alert_sink`），语音仍走 VoxCPM2 + aplay；
  UI 模式下 `board_run.py --ui`，launcher 入口默认带 `--ui`，`KITCHEN_ROUNDS=1` 可冒烟一轮。
- 真机截图验证：停 launcher → `board_run.py --ui --rounds 1 --snapshot /tmp/kitchen_ui.png`
  → 画布 640×480 完整（见提交说明）。

### 6.2 菜谱技能入口（灶台私厨）

触屏 UI 右上角蓝色 **「菜谱」** 按钮（巡检页/烹饪页互切）进入烹饪页。当前交互是**统一食材池 +
用户确认**闭环（2026-12-21 重构，替代旧的「拍一下盘点」全宽按钮与询问态）：

- **空状态两个按钮**：底部并排「手机补图」（发请求后变「收补图」，再点一次收货入池）与
  「随口说」（板载 SenseVoice 听 4 秒，解析「还有西红柿、鸡蛋」并入池）；没有食材也不再只剩重拍。
- **实时相机**：烹饪页后台每 `KITCHEN_LIVE_INTERVAL`（默认 2.5s）抓一帧，16×16 灰度签名对比
  画面变化才重新调 MiniCPM-V（默认 `MAP_MODEL=MiniCPM-V-4.7-1B`），同画面不重复烧模型；
  结果按来源 `camera` 并入食材池，空结果提示「没看到食材——换个角度或换样食材」；识别失败
  如实提示「相机识别失败——可换角度，或用手机补图/随口说」，下帧自动重试。
- **统一食材池确认页（全局共享 `data/pantry.json`）**：启动或进入/切回烹饪时自动载入管理台
  「家里的食材本」，再合并相机/手机/口述来源；多源按 `cooking.merge_inventory` 别名折叠去重
  （番茄→西红柿等），每个食材保留来源标记；右侧 chips（3 列×4 行，热区 ≥44px）点击切换
  启用 / 已去掉（去掉=从共享食材本移除，下次不再带回；恢复会重新加入）；用户点掉/移除的
  食材不会被后续识别重新激活；相机识别/手机补图收下/口述增删都原子回写同一份 `pantry.json`
  （`kitchen/pantry_store.py`，线程锁+flock+原子替换），管理台刷新即见；底部「确认看推荐」
  「手机补图」「随口说」。
- **确认门控**：食材池非空但未确认时**不推荐**；确认后调
  `cooking.recommend_or_tell(active_names, top_k=4)` 本地 163 道检索；确认后若再修改食材池
  （手机补图/口述/改食材）会回到确认页重新确认。推荐页底部「开始教学」「换一道 1/N」「改食材」。
- **开始教学 / 下一步**：`CookSession.start()/next()` 分步卡片（第 N/M 步 + 步骤文本）；
  **换一道**：在推荐列表循环切换并重置教学。
- 真机实测（停 launcher 截图）：SenseVoice 真实录音（TTS「还有西红柿和鸡蛋」）转写
  「有西红柿和鸡蛋。」；`西红柿+鸡蛋` 推荐 `西红柿炒鸡蛋 / 葱花摊鸡蛋 / 紫菜蛋花汤 / 韭菜炒鸡蛋`。

### 6.3 CRO 重构后的触屏 UI 规范（2026-12-20）

见 `docs/CRO-AUDIT-2026-12-20.md`。要点：顶栏分段 Tab「巡检 / 烹饪」+ 退出二次确认（3s 内再点）；
所有触摸热区 ≥44px；烹饪页主 CTA 随状态切换（确认页「确认看推荐」→ 推荐页「开始教学」→
做菜时「下一步」）；空状态/确认页的次按钮「手机补图」「随口说」保持等宽大字可点；
做菜模式保留**右侧实时台面小窗**（边做边看锅）+ 左侧大字步骤卡 + 进度条 + 「重做 / 换一道」；
按钮按下 80ms 高亮；交互事件写 `data/ui_events.jsonl`（`page_view/pool_confirmed/
pool_item_toggle/recipe_start/recipe_next/upload_requested/upload_merged/voice_added/...`）。

**烹饪页实时画面与识别**（`run_ui_loop(live_interval>0)`）：录入页与做菜页都持续刷新台面画面，
不再是静态图。`live_interval` 秒抓一帧（默认 0=关闭，退化为静态帧、零改动）；
板上推荐注入 `live_frame_fn` 做轻量抓帧、避开巡检相机占用——巡检只在巡检页跑、
实时抓帧只在烹饪页跑，二者不并发抢相机；抓帧失败记 `ui.live_error`、保留上一帧不闪灰屏。
`live_interval` >0 时，未确认/未做菜/未语音期间后台线程会对「画面签名变化」的帧调
`recognize_fn` 并入食材池（来源 camera）；用户确认/开始做菜/语音中时返回结果丢弃并记
`camera_result_discarded`，不会在用户做菜时改推荐。

### 6.4 设备主动请求手机补拍（2026-12-20，三触点之「采集补位」）

空状态或确认页用户点「手机补图」时：**板子主动发请求**（`request_upload_fn` 推送+
屏幕提示「已发补图请求：手机拍冰箱/橱柜上传，好了点「收补图」」）；手机拍冰箱/橱柜内腔上传 →
用户再点「收补图」→ 收件箱识别结果按来源 `phone` 并入统一食材池并回写共享 `pantry.json` → 回确认页
（管理台「菜谱与食材 → 家里的食材本」立即可见，下一轮烹饪继续复用）。

**怎么打开**（板上）：launcher 入口读环境变量 `KITCHEN_PHOTO_INBOX`（见 `board_app/main.py`）：
```sh
# 在 /root/.config/zaoling/map.env 追加（绝对路径，600 权限）
KITCHEN_PHOTO_INBOX=/maixapp/zaoling/data/photo_inbox
```
板端由 CPM Harness 工具把手机传来的图片写进这个目录（文件名任意，验图/去重在收件箱层）。
launcher 重启后生效；不设该变量时，手机补图请求/收集回调为空，点「手机补图」会诚实提示
「手机补图未配置」，不影响随口说与实时相机。

**怎么上传**（dev / 本机联调，统一站同一入口）——手机直接打开网页拍照/选图，不用命令行：
```sh
cd ~/code/zaoling
# --lan 手机才访问得到；--token 可选，设了则整站（管理台 + /capture + /api/photo/*）统一校验
python3 scripts/console.py --lan --port 8770 --data-dir data
# 手机/电脑统一入口：http://<跑服务那台机器的局域网IP>:8770/
# 手机补拍独立页（同一端口/同服务，不在管理台页内）：http://<跑服务那台机器的局域网IP>:8770/capture
# 页面里「拍冰箱 / 橱柜」→「上传照片」→ 看到"上传成功"即可回灶灵屏幕点「收补图」
```
统一站把「拍照入本」收进 `kitchen/console.py` 的「菜谱与食材 → 家里的食材本」管理区（不再单独占 Tab），JS 把图片 raw POST 到 `POST /api/photo/upload?name=...`（兼容 `/upload` 别名），
后端直接复用 `PhotoInbox.receive` 验图/去重/落盘，与板端 CPM Harness 工具写同一目录完全同构。上传失败显示**中文原因**
（空图/太大/格式不对分别提示），不会只甩英文 `bad_image`；超大包先读完再回 413，不会掐断手机连接。

**页面状态与管理区**（统一站「菜谱与食材 → 家里的食材本」，无需另开 App；支持 PC 选图、手机链接上传，以及食材本增删改备注 / 照片详情与删除）：
- 状态行：请求/收到/重复/拒绝/合并计数，取自 `GET /api/photo/status`；
- 历史回看：最近 30 张**已被消费的补拍图**（自己上传、设备收编）缩略图 + 时间，取自 `GET /api/photo/history`（读 `consumed.jsonl`）+ `GET /api/photo/photo/<name>`；**看不到设备固定机位采集的画面——那部分只在板上，手机不展示**；
- 上传后自动刷新状态与历史。**只读**：手机只写一张图、不写决策——`collect()`（取图→旋正压缩→`inventory_from_photos` 合并→重算推荐）只在设备端；不碰安全状态机、不影响盘点/告警处置。

**鉴权**（可选，共享口令，全站统一）：`scripts/console.py --token <口令>` 后，`/`、`/capture`、所有 `/api/*`（含 `/api/photo/upload`）都要 `X-Console-Token: <口令>` 或 URL `?token=<口令>`；
页面自身请求会自动带上同一口令。板端当前部署不设 token（家庭可信局域网直接打开 8770），不再有 8765 第二套 token。
口令只是同网段防误入，**不是**公网鉴权——不要暴露到公网、不要传敏感图。

- 本机自测也可不开网页直接传（统一站端口 8770）：
  `curl --data-binary @fridge.jpg 'http://127.0.0.1:8770/api/photo/upload?name=fridge.jpg'`
  （设了 `--token` 时加 `-H 'X-Console-Token: <口令>'` 或 `?token=<口令>`）
- `curl 'http://127.0.0.1:8770/api/photo/status'` 看状态计数；`/api/photo/history` 看历史；`/api/photo/health` 看待收/已消费/健康。
- 默认只绑 `127.0.0.1`（只有跑服务那台机器能开网页）；**手机要从自己浏览器上传必须 `--lan`**。
- 板端由 systemd `zaoling-console.service` 托管统一站（8770），同时写/读 `/maixapp/zaoling/data/photo_inbox`；
  `python3 -m kitchen.photo_inbox` 与 8765 独立服务仅保留为历史调试入口，不再由部署脚本安装，不改变 §0.1「主交互必须是常驻设备」的边界。

**屏幕操作（统一食材池）**：空状态与确认页都有「手机补图」按钮；第一次点发请求并变
「收补图」，第二次点收件箱合并识别，按来源 `phone` 并入食材池（确认页 chips 上会标注来源），
用户核对后点「确认看推荐」。若收件箱为空提示「还没收到新图」；全失败提示「补拍图没看清（N 张）」。
事件以 `upload_requested / upload_waiting / upload_merged / upload_empty /
upload_merge_failed / upload_unavailable` 写 `ui_events.jsonl`，收件箱侧写
`photo_events.jsonl`，逐条可复核。旧的 `upload_skipped` 询问态已删除。


### 6.5 MiniCPM-o 实时问答（2026-12-21，P0 + P1）

语音口令「问AI / 教学模式」或语音开放问题自动升级进入实时问答（顶栏只保留「语音」入口；需有实时预览 + 板端 `AudioIO` 或官方 `map_omni_cam2` 交接条件）：
进入后本地常驻语音监听暂停、全屏显示实时台面与回复文本，底部「结束实时问答」退出并恢复；
巡检进行中不允许进入，实时问答期间不触发巡检/不消费相机识别/不处理本地语音队列。
进程内会话（P1）走 `wss://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-5.5`，
复用预装 `device/o5_vendor/audio_io.py` 的 subband AEC 与 ducking；预检失败或 `ready` 前失败
预装 `map_omni_cam2` 硬编码的 4.5 已下线（404），qa/prod 的 `handoff_app` 已置空：失败时留在灶灵 UI 提示，不自动切到其他应用；自动升级(voice_auto)同样禁止交接。
动作边界：o 只做问答，不控制灶台/电器/点火/计时器，步骤执行仍走原确定性 `voice_flow`。

**开关**：`KITCHEN_NO_OMNI=1`（或 `--no-omni` / `KITCHEN_OMNI=off`）关闭本模式（语音口令/开放问题不再升级 Omni）；
`KITCHEN_OMNI_MODEL` / `KITCHEN_OMNI_URL` 可覆盖模型与端点；qa/prod 的 `omni:` 配置在
`env/qa.yaml` / `env/prod.yaml`。板端需先 `set -a; . /root/.config/zaoling/map.env; set +a`
（当前已实测该 Key 能完成 realtime `queue_done → session.created` 握手；真板双工音频听感与
`switch_app` 凭据继承仍需现场点一次确认，见 `docs/OMNI-REALTIME-2026-12-21.md`）。
