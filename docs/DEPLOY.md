# 板端部署 preflight 清单（松果CAM · D0-D1 执行，2026-12-18 立）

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

- [ ] 一条命令留证（先于首帧判定）：`python3 scripts/board_preflight.py --env-file ~/.config/kitchen-agent/map.env --output data/board_evidence.json`（采集主机/内存/磁盘/时钟偏差/MAP 验权/busy 锁/runtime；`hostkind=board` 且无 FAIL 才算过）；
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
