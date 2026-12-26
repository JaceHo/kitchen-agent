# 按模式分音色：巡检男声 / 烹饪女声（2026-12-21）

## 目标

同一台松果CAM在两种功能模式下使用不同、符合场景预期的播报音色：

- **巡检 / 告警**：沉稳可靠的成年男声（安全提醒可信、压得住现场）；
- **烹饪 / 做菜**：温柔亲切的成年女声（家常指导放松、愿意听）。

要求 dev（Mac 本机 VoxCPM2）、qa（板端 + 官方 MAP）、prod（评审冻结配置）三套环境都生效。

## 实现

VoxCPM2 官方支持 Voice Design：把自然语言音色描述放在目标文本开头的圆括号中，
无需参考音频，中英文描述均支持（30 语言）。Map `/v1/audio/speech` 与 dev 本机
VoxCPM2 都走同一模型接口，因此用同一套文本前缀即可覆盖三环境，无需各后端加私有参数。

- 新增 `kitchen/voice_profiles.py`：
  - `patrol`: `(沉稳可靠的成年男声，声音低沉清晰，语速适中)` → `patrol_male_steady`
  - `recipe`: `(温柔亲切的成年女声，声音清晰明亮，语气自然温暖，语速适中)` → `recipe_female_warm`
  - 配置优先级：`KITCHEN_VOICE_PATROL_INSTRUCTION` / `KITCHEN_VOICE_RECIPE_INSTRUCTION`
    > `env/<profile>.yaml` 的 `voice.profiles.<mode>.instruction` > 内置默认值；
  - 页面/模式归一：`recipe/烹饪/做菜`（旧别名 `菜谱`） → 女声；`patrol/home/away/audit/空` → 男声；
  - 文本已以 `(` 开头时视为调用方显式指定风格，不重复叠加前缀。
- `kitchen/board.py::VoiceSink`：
  - `__call__(msg, mode=None)`：不传 mode 保持旧原样合成行为（兼容旧调用/测试）；
    传 mode 时加音色前缀；
  - TTS 缓存键升级为 `v2` 并纳入 `profile.id + instruction`，同一句巡检男声/烹饪女声
    不会互相命中错误音色缓存。
- `kitchen/board_ui.py`：
  - `build_sinks` 的 `voice_callout` 支持 `mode`，默认按 `ui.page` 解析，并写
    `<voice_profile> <mode> · <id> · <label>` 日志便于真机核对；
  - `run_ui_loop` 在 `_speak` 入队时捕获目标模式（切烹饪提示 = 女声、切回巡检 = 男声），
    异步队列播报期间页面再变也不串音色；
  - 巡检后台告警 `wsinks["voice_callout"]` 固定为 `patrol` 男声，即使巡检返回时用户已
    切到烹饪页，安全告警仍是可信男声；旧单参测试桩原样兼容。
- `kitchen/board.py::make_sinks`：非 UI 巡检入口的 `voice_callout` 固定传 `mode="patrol"`。
- 三套环境配置都显式写入 `voice.profiles`：
  - `env/dev.yaml`：本机 VoxCPM2
  - `env/qa.yaml`：MAP VoxCPM2（新增 `voice.model: VoxCPM2`）
  - `env/prod.yaml`：新增冻结 `voice` 段（`model: ${VOXCPM_MODEL:-VoxCPM2}` + 两套 profiles）

官方依据：
- OpenBMB VoxCPM2 声音设计：https://openbmb.cn/docs/guides/voxcpm/voxcpm-2
  （括号描述示例 `(年轻女性，声音温柔甜美，语速适中)…`）
- VoxCPM docs Usage Guide：https://voxcpm.readthedocs.io/en/latest/usage_guide.html
  （Voice Design：control instruction 写在目标文本前圆括号内，中英文均支持）

## 验证（2026-12-21）

### 单元/回归测试

- 新增 `tests/test_voice_profiles.py`：三环境配置、env 覆盖、前缀不重复、缓存隔离、
  `build_sinks` 按页/显式 mode 路由、`run_ui_loop` 切换目标模式捕获、
  巡检告警固定男声。
- 全量：`1156 passed, 19 skipped`（`/opt/homebrew/bin/pytest tests/ -q`，2026-12-21 最终轮）。

### 同句控制实验（MAP VoxCPM2）

固定同一句「请把火关小一点，我马上帮你看着灶台。」对比不同描述（librosa pyin F0）：

| 输入 | 中位 F0 | 说明 |
|---|---:|---|
| 无前缀默认 | 112.6 Hz | 原行为，偏男声/默认 |
| 巡检描述 | 139 Hz（长句 on-board 文本） | 成熟男声区间 |
| 烹饪描述（最终 f7） | 218 Hz | 成年女声区间，音量/清晰度更好 |

曾比较的候选：`(年轻女性，声音温柔甜美，语速适中)` 271 Hz 偏幼甜；
`(温柔亲切的成年女声，声音柔和自然，语速适中)` 长句仅 0.22 峰值/RMS 0.024；
最终改为「声音清晰明亮，语气自然温暖」后峰值 0.63 / RMS 0.069 / 218 Hz。

### Dev 本机 VoxCPM2（Mac，真实模型真实合成）

`./misc_service/dev.sh voice start` → `local_voice.synthesize_speech_local`
（真实 48k WAV，librosa pyin）：

| 模式 | 文本 | F0 | 有声帧 | 峰值 |
|---|---|---:|---:|---:|
| 巡检男声 | 好嘞，回到巡检模式。我继续帮你看着灶台和水槽，有情况马上叫你。 | 124 Hz | 137 | 0.28 |
| 烹饪女声（最终指令） | 好嘞，已进入烹饪模式。今晚吃什么？把食材放到镜头下面，我帮你看看能做啥。 | 247 Hz | 275 | 0.14 |

### 真机（松果CAM WiFi `192.168.31.186`）

部署：`PINECAM_WIFI_SSH=root@192.168.31.186 ./scripts/deploy_qa.sh --apply`；
停 launcher 直启 `/maixapp/apps/kitchen_agent/main.py`，aplay 回放真实口令 WAV：

- 说「今晚吃什么」→ `ui_events.jsonl`：
  `voice_mode_switch target=recipe changed=true`；日志：
  `<voice_callout> 好嘞，已进入烹饪模式…` +
  `<voice_profile> recipe · recipe_female_warm · 亲切女声`；
  新缓存 `tts_62cded3d…wav`（10.88s），回传 Mac 分析：**F0 218 Hz，峰值 0.63， voiced 447**；
- 说「回到巡检」→ `voice_mode_switch target=patrol`；日志：
  `<voice_profile> patrol · patrol_male_steady · 沉稳男声`；
  缓存 `tts_8d185dd2…wav`（6.72s）：**F0 139 Hz，峰值 0.56， voiced 160**；
- 两段缓存音频用本地 SenseVoice 回检文本与原文一致，未把括号里的音色描述念出来；
- 测试后已 kill 测试进程并 `systemctl start launcher.service`，设备恢复桌面 launcher。

### 真机边界

- 音色主观听感（是否“可靠/亲切”）未由人耳评分，当前用 F0 / 响度 / 可懂度作为
  可复算代理；最终听感建议在竞赛现场扬声器上人工确认一次。
- 本轮未重启设备；测试结束已恢复 launcher 桌面。

## 2026-12-26 巡检「两个男声」修复

真机反馈：巡检模式里念「巡检提醒：药品瓶。」和「我就在巡检模式呢，灶台和水槽都盯着。」
像两个男声，其中一个很低沉有点可怕。回传两段缓存 WAV 做 F0 对比：报警句中位 F0
**60.7 Hz**（极端低沉），模式应答 **122.5 Hz**（正常男声）。根因是 VoxCPM2
Voice Design 每次生成都会重新采样音色，短告警+「声音低沉」描述漂到了极低音高；
同时后台巡检告警播报没走 pause/resume，常驻麦把自己念的「巡检提醒…」听成模式口令，
又回一句「我就在巡检模式呢…」，两个音色叠加出现。

修复（SOTA：参考音频锁定音色，官方 VoxCPM2 `reference_wav_path` / MAP `ref_audio`）：
- `assets/voice_refs/patrol_male_steady_16k.wav`：用正常男声（F0≈122 Hz）应答句做
  16k 单声道参考音频；qa/prod 的 `voice.profiles.patrol.reference_audio` 指向它；
  `VoiceSink` 合成时附 MAP `ref_audio` data URI，缓存 key 升 v4 纳入参考音频签名；
- 巡检指令去掉「声音低沉」改为 `(自然清晰的成年男声，语气沉稳可靠，语速适中)`；
- 真机复验发现 MAP VoxCPM2 **同时**给 `ref_audio` + 括号 Voice Design 风格前缀
  会产出无浊音气声/耳语（pyin voiced=0、ZCR≈1–2kHz）；因此有参考音频时只送
  `ref_audio` + 纯文本（实测 F0≈111Hz、voiced 正常），v4 缓存避免复用坏音色；
- 所有 TTS（菜谱队列 + 后台巡检告警）统一串行播放护栏：播放前 pause 常驻监听、
  播完留 0.35s 尾音再 resume；播放窗内常驻队列只丢弃「像 TTS 回声」的文本
  （`voice_echo_dropped`），不吞「下一步 / 重复」等真实短命令；
- 常驻模式口令加 `ambient=True` 严格收口：拒绝「巡检提醒药品瓶罐」「巡检醒」
  「我就在巡检模式呢…」等回声/噪声碎片，手动语音按钮保持原宽松识别。