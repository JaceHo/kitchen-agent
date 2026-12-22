# 声 · 光 · 电 · 屏 统一反馈规范（灶灵 ZaoLing）

> 单一真源：`kitchen/feedback.py`（cue 数据结构 + 提示音 WAV 生成 + 规范表）。
> 执行层：`kitchen/board_ui.py`（屏幕边框 / 补光灯脉冲 / 提示音 / 事件记录）。
> 本页由 `tests/test_p0_feedback_console_metrics.py` 对照 `feedback.CUES` 守门，文档与代码不得漂移。

## 1. 设计目标

线下厨房嘈杂、用户不一定盯着屏幕。灶灵把**补光灯**从原来的“休眠开关”升级为**硬件反馈语言**：同一类事件在 **屏幕边框颜色与时长 / 补光灯脉冲 / 提示音 / 语音提示** 上用同一套编码，用户和评委 1 秒内能分清：

- **1 次短闪** = 唤醒/听到了（wake）
- **2 次快闪** = 认到了/确认完成（recognized）
- **2 次慢闪（琥珀）** = 需要留意/待判定（warn / unknown）
- **3 次快闪（红屏）** = 危险告警（danger）
- **2 次快闪（青绿）** = 我在这里/已确认（ack）
- **1 次蓝闪** = 离开厨房模式（mode_away）；**1 次青绿闪** = 回到在家模式（mode_home）
- **2 次橙闪** = 计时到点（timer_due）

## 2. Cue 规范表（与 `kitchen/feedback.py::CUES` 对齐）

| cue | 含义 | 屏幕边框色 | 屏幕时长 | 补光灯脉冲 | 提示音 | 语音提示 |
|---|---|---|---|---|---|---|
| `wake` | 唤醒/就绪 | `#29ae98` 青绿 | 600ms | 1 闪（亮 0.18s） | 单短音 880Hz×0.10s | 我在，随时可以说。 |
| `recognized` | 识别成功/入池 | `#29ae98` 青绿 | 700ms | 2 快闪（亮 0.09s / 停 0.08s） | 双短音 880→1040Hz | 看到了，先核对一下。 |
| `warn` | 需要留意 | `#ffbe3c` 琥珀 | 1200ms | 2 慢闪（亮 0.28s / 停 0.20s） | 双低音 520Hz×2 | 灶台需要留意，请确认。 |
| `unknown` | 待判定/转人工 | `#ffbe3c` 琥珀 | 1200ms | 3 慢闪（亮 0.24s / 停 0.16s） | 三低音 440Hz×3 | 我没看清，麻烦你确认一下。 |
| `danger` | 危险告警 | `#eb545c` 红 | 1600ms | 3 快闪（亮 0.12s / 停 0.08s） | 三连急促音 880/880/980Hz | 灶台危险，立刻处理！ |
| `ack` | 已确认/我在这里 | `#46d39a` 绿 | 900ms | 2 快闪（亮 0.12s / 停 0.10s） | 单确认音 1040Hz | 好，记下了，90 秒内不再重复告警。 |
| `mode_away` | 离开厨房模式 | `#6eb4ff` 蓝 | 700ms | 1 闪（亮 0.22s） | 单中音 660Hz | 好，离开厨房我也继续盯着灶台。 |
| `mode_home` | 回到厨房/在家 | `#29ae98` 青绿 | 700ms | 1 闪（亮 0.16s） | 单中音 740Hz | 好，回到厨房模式。 |
| `timer_due` | 计时到点 | `#ff965a` 橙 | 1000ms | 2 闪（亮 0.14s / 停 0.10s） | 双高音 1040Hz×2 | 计时到了。 |

> 语义口径：`away` 指**离开厨房/无人值守**，不写成“离家”；旧语音口令「我出门了」仅作为兼容输入别名保留（`voice_flow` / `state._MODE_ALIASES`）。

## 3. 触发点（全部为确定性规则，不依赖模型）

| 触发事件 | cue | 触发条件 | 落在哪条 audit_log |
|---|---|---|---|
| 语音监听就绪开场（`scripts/board_run.py::_greet_ready`） | `wake` | ASR 预热成功、首屏问候 | 暂只记 UI feedback 事件（先于主循环 audit store 创建）；进入主循环后所有 cue 都由对应审计携带 |
| 食材入池（相机/手机补图/口述） | `recognized` | `add_ingredients` 有新增（`added` 非空） | `pool/add` 的 `meta.feedback` |
| 巡检风险等级跃变 | `warn` / `unknown` / `danger` | `patrol` 报告 `risk` 进入 warn/unknown/danger **且与上一轮不同**（防告警轰炸） | `patrol/round` 的 `meta.feedback` |
| 我在这里（按钮 / harness 动作） | `ack` | 触屏「我在这里」或 harness `acknowledge_alert` | `patrol/ack` 的 `meta.feedback` |
| 模式切换（触屏按钮） | `mode_away` / `mode_home` | 「切到离开厨房/切到在家」；同时语音说明常规逻辑（宽限秒数/会升级告警） | `patrol/mode_toggle` 的 `meta.feedback` |
| 做菜计时到点 | `timer_due` | `CookSession.tick()` 返回到点计时器 | `cook/timer_due` 的 `meta.feedback` |

计分与告警口径：
- `danger` 触发后仍走原有分级动作（`screen_alert` + `voice_callout` + `push`），反馈层只负责**统一硬件表达**，不替代处置链；
- 巡检 `risk` 持续不变时不重复闪灯/响提示音（语音/推送原本也只在跃变时触发）；
- 休眠时 `enter_sleep_screen()` 会取消进行中的闪灯任务并清空 active cue，避免熄屏后灯光又亮。

## 4. 审计记录格式

每次 emit 都会追加到 `KitchenUI.feedback_events`（保留最近 40 条），并可嵌入对应 `audit.jsonl` 记录的 `meta.feedback`：

```json
{
  "cue": "danger",
  "label": "危险告警",
  "source": "patrol",
  "color": "#eb545c",
  "screen_ms": 1600,
  "light": {"pulses": 3, "on_s": 0.12, "off_s": 0.08},
  "sound": "三连急促音",
  "voice": "灶台危险，立刻处理！"
}
```

- 不新增 `audit_log` 的 kind（保持 `patrol/pool/select/cook/diet` 五类统计不变）；复用原动作记录的 `meta.feedback`；
- `cook/timer_due` 为新增 action（归属 `cook` kind），不改变 `cook/start`、`cook/done` 统计口径；
- 模拟器（管理台「模拟灶灵」）只在内存演算状态机与回答，**不写入真实 `audit.jsonl`**，不触发真实硬件。

## 5. 执行层与降级边界

- **屏幕**：`render()` 在原有布局完成后叠加 4px 边框（只画边框，不改按钮/卡片/文字几何），持续 `screen_ms` 后自动失效；
- **补光灯**：真机（`_maix is None` 且存在 `maix.light.Light`）后台线程按脉冲参数 `on()/off()`，结束时恢复原状态；测试/假硬件/无 maix 环境安全 no-op；
- **提示音**：`feedback.write_tone_wav()` 纯标准库生成 16kHz 单声道 WAV；真机调用 `board.play_wav()`（`aplay plughw:0,1`）；Mac/测试无 `aplay` 时安全 no-op；支持注入 `feedback_sound_fn` / `feedback_light_fn` 供测试断言；
- **语音**：由既有 VoxCPM2 语音链按模式播报（巡检固定沉稳男声、烹饪固定亲切女声，见 `kitchen/voice_profiles.py`）；本规范只定义文案提示，不绕过既有播报队列。

## 6. 复算与测试

```bash
python3 -m pytest tests/test_p0_feedback_console_metrics.py -q
python3 - <<'PY'
from kitchen.feedback import CUES, spec_rows
print(len(CUES), [c.key for c in CUES.values()])
print(spec_rows()[0])
PY
```

管理台「通知与硬件」Tab 会读取 `feedback.spec_rows()` 展示同一张规范表，确保文档、代码、现场演示看到的是同一套反馈语言。