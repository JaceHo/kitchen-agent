# 三环境体系（dev / qa / prod）· 2026-12-18 立

> 一份代码，三种跑法。切换只认 `KITCHEN_ENV`，配置只认 `env/<profile>.yaml`。
> 「模仿环境」指：没有真板时用夹具帧/console sink 在 Mac 上跑通全链路（dev）。

| profile | 跑在哪 | 相机 | 模型 | 推送 | 用途 |
|---|---|---|---|---|---|
| **dev**（默认） | Mac 本机 | 夹具帧 `tests/fixtures/` | 本地 llama.cpp `:8081`（MiniCPM-V-4.6） | 无（console） | 开发、单测、演示兜底；日志与真机隔离 |
| **qa** | 松果CAM 实机 | CPM Harness（拍完先 `close()`） | 官方 MAP API（`MAP_API_BASE`/`MAP_MODEL`） | Server酱/WxPusher | 板上演进：外设、busy 锁、NTP、真实证据链 |
| **prod** | 评审现场 | 同 qa | 冻结 | 冻结 | DEMO 视频/评委演示：阈值、state、隐私口径全部锁定，禁 OTA |

## 用法

```bash
export KITCHEN_ENV=dev                 # 默认，可省
python3 scripts/verify_env.py dev      # 本机全查：端点/夹具/coverage/recommend
python3 scripts/verify_env.py qa       # 设备在途项诚实 SKIP
python3 scripts/verify_env.py prod     # 锁一致性（阈值 vs actions.py、state vs dev/qa）
python3 scripts/verify_env.py all
```

密钥只走环境变量（`WX_SENDKEY`、`MAP_API_KEY`/`MODELBEST_API_KEY` 等），配置里用 `${VAR}` 占位展开；`env/local.yaml` 不入库（rsync 已排除）。
qa 走官方 MAP 时：`MAP_API_BASE=https://api.modelbest.cn/v1`（或完整 `/v1/chat/completions`，代码自动归一）、`MAP_MODEL` 以 `GET /v1/models` 为准、`MAP_API_KEY` 为个人 Key（Bearer）；`verify_env.py qa` 会做真实 `/v1/models` 验权。详见 `docs/COMPETITION-AUDIT-2026-12-20.md` §4。

## 部署到实机（qa）

```bash
PINECAM_SSH=root@<设备IP> ./scripts/deploy_qa.sh          # dry-run
PINECAM_SSH=root@<设备IP> ./scripts/deploy_qa.sh --apply  # rsync + 远端 compileall
```

前置纪律见 `docs/DEPLOY.md`：凭证绑定 → NTP 同步 → 退出占用摄像头的应用 → 再跑第一条判定。
地址与账号以实机为准（SSH `root`/`sipeed~` 为官方支持渠道口径）。

## 硬件安装输入

支架/开孔以 `docs/MOUNTING.md` 为准（官方规格 + MaixCAM2 原厂 STEP；该 STEP 为原厂参考、非生产签核图，一切以实机复测为准）。三个点位：kitchen 灶台斜上方 ~2.2m 俯视 / living 客厅高位 / door 入户门内侧。

## 变更纪律

- prod 是**冻结镜像**：改阈值/口径 = 改 `env/prod.yaml` 且必须同步 `docs/PITCH.md` 口径出处；
- dev 日志写 `data/events.dev.jsonl`，永不混入真机 `data/events.jsonl`；
- 新增读取点一律「显式传参 > profile > 旧常量/环境变量」三级回落（`kitchen/settings.py`）。
