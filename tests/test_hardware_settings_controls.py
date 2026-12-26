#!/usr/bin/env python3
"""管理台「通知与硬件 → 硬件状态与参数」可调 + 音色示例/选择 + 板端热更新回归。"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from kitchen import board_ui, console, household_presets, state as state_mod, voice_profiles  # noqa: E402
from kitchen.power import IdlePowerPolicy  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from test_power_sleep import _events, _make_ui  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_limits():
    state_mod.reset_runtime_limits()
    yield
    state_mod.reset_runtime_limits()


def _raw_household(tmp_path: Path) -> str:
    return (tmp_path / "household.json").read_text(encoding="utf-8")


def test_save_hardware_settings_custom_validation_and_backup_restore(tmp_path):
    household_presets.apply_preset(tmp_path, "demo", now=1700000000)
    before = _raw_household(tmp_path)

    payload = {
        "safety": {
            "stove_hot_threshold": 0.65,
            "person_grace_sec": 45,
            "away_return_grace_sec": 12,
            "ack_sec": 120,
        },
        "power": {"idle_dim_sec": 10, "idle_sleep_sec": 30},
        "voice": {"patrol_id": "patrol_male_deep", "recipe_id": "recipe_female_lively"},
    }
    res = household_presets.save_hardware_settings(tmp_path, payload, now=1700000001)
    assert res["ok"] is True
    active = res["active"]
    assert active["id"] == "custom" and active["custom"] is True
    assert active["base_id"] == "demo" and active["base_label"] == "演示"
    # 调参不能改掉营养成员/忌口
    assert active["members"] == ["adult_general", "adult_female"]
    rs = household_presets.runtime_settings(tmp_path)
    assert rs["safety"] == {"stove_hot_threshold": 0.65, "person_grace_sec": 45.0,
                            "away_return_grace_sec": 12.0, "ack_sec": 120.0}
    assert rs["power"] == {"idle_dim_sec": 10.0, "idle_sleep_sec": 30.0}
    assert rs["voice"]["patrol"]["id"] == "patrol_male_deep"
    assert rs["voice"]["patrol"]["label"] == "浑厚男声"
    assert rs["voice"]["recipe"]["label"] == "活泼女声"

    # 部分更新：只改省电，其余当前值保留
    res2 = household_presets.save_hardware_settings(
        tmp_path, {"power": {"idle_dim_sec": 5, "idle_sleep_sec": 20}}, now=1700000002)
    assert res2["settings"]["safety"]["stove_hot_threshold"] == 0.65
    assert res2["settings"]["voice"]["patrol"]["label"] == "浑厚男声"
    assert res2["settings"]["power"] == {"idle_dim_sec": 5.0, "idle_sleep_sec": 20.0}

    # 校验失败必须 400 级中文业务错误，并且不改盘
    stable = _raw_household(tmp_path)
    bad_cases = [
        ({"safety": {"stove_hot_threshold": 2}}, "灶热阈值"),
        ({"safety": {"person_grace_sec": "abc"}}, "在家宽限"),
        ({"safety": {"away_return_grace_sec": 0}}, "离开厨房宽限"),
        ({"safety": {"ack_sec": 5}}, "确认时长"),
        ({"power": {"idle_dim_sec": 50, "idle_sleep_sec": 30}}, "不能晚于熄屏"),
        ({"power": {"idle_sleep_sec": 9999}}, "熄屏时间"),
        ({"voice": {"patrol_id": "recipe_female_warm"}}, "巡检音色"),
        ({"voice": {"recipe_id": "nope"}}, "菜谱音色"),
    ]
    for body, needle in bad_cases:
        with pytest.raises(ValueError) as ei:
            household_presets.save_hardware_settings(tmp_path, body)
        assert needle in str(ei.value)
        assert _raw_household(tmp_path) == stable

    # 熄屏填 0 = 关闭闲时省电，降亮也归零
    res3 = household_presets.save_hardware_settings(
        tmp_path, {"power": {"idle_dim_sec": 20, "idle_sleep_sec": 0}})
    assert res3["settings"]["power"] == {"idle_dim_sec": 0.0, "idle_sleep_sec": 0.0}

    # reset = 回到默认示例参数，但仍保留成员，可继续保存
    res4 = household_presets.save_hardware_settings(tmp_path, {"reset": True})
    assert res4["settings"]["safety"] == household_presets.DEFAULT_SAFETY
    assert res4["settings"]["power"] == household_presets.DEFAULT_POWER
    assert res4["settings"]["voice"]["patrol"]["id"] == "patrol_male_steady"
    assert res4["active"]["members"] == ["adult_general", "adult_female"]

    # 每次保存都会把「保存前」写进 household_prev.json，restore 回到最近一次保存前
    restored = household_presets.restore_previous(tmp_path)
    assert restored["current"]["active"]["id"] == "custom"
    assert household_presets.runtime_settings(tmp_path)["power"] == {
        "idle_dim_sec": 0.0, "idle_sleep_sec": 0.0}

    # 独立的回滚验证：演示预设 -> 自定义 -> restore 回到演示
    d2 = tmp_path / "restore_case"
    household_presets.apply_preset(d2, "demo", now=1700000000)
    household_presets.save_hardware_settings(d2, {
        "safety": {"stove_hot_threshold": 0.6, "person_grace_sec": 30,
                   "away_return_grace_sec": 15, "ack_sec": 90},
    }, now=1700000001)
    restored = household_presets.restore_previous(d2)
    assert restored["current"]["active"]["id"] == "demo"
    assert household_presets.runtime_settings(d2)["safety"]["away_return_grace_sec"] == 15.0
    assert household_presets.runtime_settings(d2)["safety"]["person_grace_sec"] == 30.0


def test_save_hardware_settings_without_existing_active_creates_custom(tmp_path):
    res = household_presets.save_hardware_settings(
        tmp_path, {"voice": {"recipe_id": "recipe_female_clear"}})
    assert res["active"]["id"] == "custom" and res["active"]["base_label"] == "默认参数"
    assert res["settings"]["safety"] == household_presets.DEFAULT_SAFETY
    assert res["settings"]["voice"]["recipe"]["label"] == "清亮女声"
    assert household_presets.load_active(tmp_path)["id"] == "custom"
    # 损坏/臆造 id 的 household 文件仍拒绝
    (tmp_path / "household.json").write_text(json.dumps(
        {"active": {"id": "evil", "custom": False}}), encoding="utf-8")
    assert household_presets.load_active(tmp_path) is None


def test_voice_profile_reads_household_choice_and_reference_audio_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "qa")
    monkeypatch.setenv("KITCHEN_HOUSEHOLD_DIR", str(tmp_path))
    monkeypatch.delenv("KITCHEN_VOICE_PATROL_INSTRUCTION", raising=False)
    monkeypatch.delenv("KITCHEN_VOICE_RECIPE_INSTRUCTION", raising=False)

    # 未保存 household 时：qa 巡检仍用固定参考音频（默认契约不变）
    default_patrol = voice_profiles.voice_profile("patrol")
    assert default_patrol.label == "沉稳男声"
    assert default_patrol.reference_audio.endswith("assets/voice_refs/patrol_male_steady_16k.wav")

    household_presets.save_hardware_settings(tmp_path, {
        "voice": {"patrol_id": "patrol_male_deep", "recipe_id": "recipe_female_clear"},
    })
    patrol = voice_profiles.voice_profile("patrol")
    recipe = voice_profiles.voice_profile("recipe")
    assert patrol.label == "浑厚男声" and "浑厚" in patrol.instruction
    # 换到非默认巡检音色时不能继续被默认参考音频锁死说话人
    assert patrol.reference_audio == ""
    assert recipe.label == "清亮女声" and "清亮" in recipe.instruction
    assert voice_profiles.apply_voice_instruction("下一步", "recipe").startswith("(清亮自然")
    # 缓存身份必须随音色选择改变
    assert patrol.id != default_patrol.id and patrol.instruction != default_patrol.instruction

    # 选回默认巡检音色：重新继承 qa 固定参考音频
    household_presets.save_hardware_settings(tmp_path, {
        "voice": {"patrol_id": "patrol_male_steady", "recipe_id": "recipe_female_warm"},
    })
    back = voice_profiles.voice_profile("patrol")
    assert back.label == "沉稳男声"
    assert back.reference_audio.endswith("assets/voice_refs/patrol_male_steady_16k.wav")

    # 显式环境变量仍然优先级最高（测试/排障不被 household 覆盖）
    monkeypatch.setenv("KITCHEN_VOICE_PATROL_INSTRUCTION", "(临时测试男声)")
    assert voice_profiles.voice_profile("patrol").instruction == "(临时测试男声)"


class _Server:
    def __init__(self, data_dir):
        self.srv = console.make_server(
            "127.0.0.1", 0, data_dir=data_dir,
            recipes_path=ROOT / "kitchen" / "recipes.json",
            now_fn=lambda: 1766380000.0)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path):
        req = urllib.request.Request(self.url(path))
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()

    def post(self, path, obj):
        data = json.dumps(obj or {}).encode("utf-8")
        req = urllib.request.Request(
            self.url(path), data=data, method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def test_console_hardware_controls_html_api_and_simulator_sync(tmp_path):
    srv = _Server(tmp_path)
    try:
        st, html_b = srv.get("/")
        html = html_b.decode("utf-8")
        assert st == 200 and "状态只读 · 参数可调" in html
        for needle in ("hwStoveHot", "hwPersonGrace", "hwAwayGrace", "hwAck",
                       "hwIdleDim", "hwIdleSleep", "hwVoicePatrol", "hwVoiceRecipe",
                       "保存并生效", "填入默认示例", "默认示例：降亮 30 秒", "示例：",
                       "hw-edit", "saveHardwareSettings"):
            assert needle in html, needle
        assert "随场景预设写入" not in html

        st, body = srv.get("/api/notify")
        n = json.loads(body)
        assert st == 200
        assert n["hot_reload"] is True
        assert len(n["voice_options"]["patrol"]) >= 3
        assert len(n["voice_options"]["recipe"]) >= 3
        for mode in ("patrol", "recipe"):
            for opt in n["voice_options"][mode]:
                assert opt["description"] and opt["example_text"]
                assert opt["instruction"].startswith("(")
        assert n["defaults"]["safety"] == household_presets.DEFAULT_SAFETY
        assert n["defaults"]["power"] == household_presets.DEFAULT_POWER
        assert n["defaults"]["voice"]["patrol"]["label"] == "沉稳男声"
        assert n["voice"]["patrol"]["label"] == "沉稳男声"
        assert n["voice"]["recipe"]["label"] == "亲切女声"
        assert n["voice_examples"]["patrol"] and "灶台" in n["voice_examples"]["patrol"]

        # 套用演示预设后再自定义：接口保存 + 模拟器同步 + 报告刷新
        st, _ = srv.post("/api/presets/apply", {"preset": "demo"})
        assert st == 200
        payload = {
            "safety": {"stove_hot_threshold": 0.72, "person_grace_sec": 35,
                       "away_return_grace_sec": 11, "ack_sec": 80},
            "power": {"idle_dim_sec": 8, "idle_sleep_sec": 25},
            "voice": {"patrol_id": "patrol_male_clear", "recipe_id": "recipe_female_warm"},
        }
        st, out = srv.post("/api/hardware/settings", payload)
        assert st == 200 and out["ok"] is True
        rep = out["report"]
        assert rep["safety"]["stove_hot_threshold"] == 0.72
        assert rep["safety"]["away_return_grace_sec"] == 11.0
        assert rep["safety"]["source"] == "自定义（基于 演示）"
        assert rep["power"] == {"idle_dim_sec": 8.0, "idle_sleep_sec": 25.0}
        assert rep["voice"]["patrol"]["label"] == "清亮男声"
        assert rep["custom"] is True
        assert rep["voice_examples"]["patrol"] == "巡检提醒：灶台还在加热，请留意。"

        st, body = srv.get("/api/sim")
        sim = json.loads(body)
        assert sim["limits"]["stove_hot_threshold"] == 0.72
        assert sim["limits"]["person_grace_sec"] == 35.0
        assert sim["limits"]["away_return_grace_sec"] == 11.0
        assert sim["limits"]["ack_sec"] == 80.0
        assert sim["preset"]["label"] == "自定义"

        # 非法输入：400 + 自然中文提示，不能出现技术错误/堆栈
        for bad, needle in (
            ({"safety": {"stove_hot_threshold": 5}}, "灶热阈值"),
            ({"power": {"idle_dim_sec": 0, "idle_sleep_sec": 10,
                        "idle_dim_sec": 30}}, None),
        ):
            if needle is None:
                continue
            st, err = srv.post("/api/hardware/settings", bad)
            assert st == 400 and err.get("ok") is False
            assert needle in err["error"]
            assert "Traceback" not in err["error"] and "ValueError" not in err["error"]
            raw = json.dumps(err, ensure_ascii=False)
            assert "Traceback" not in raw and "Exception" not in raw
        st, err = srv.post("/api/hardware/settings", {"voice": {"recipe_id": "bad_id"}})
        assert st == 400 and "菜谱音色" in err["error"]

        # reset 回到默认示例，成员仍保留
        st, out = srv.post("/api/hardware/settings", {"reset": True})
        assert st == 200
        assert out["report"]["safety"]["stove_hot_threshold"] == 0.5
        assert out["report"]["power"] == {"idle_dim_sec": 30.0, "idle_sleep_sec": 90.0}
        assert out["report"]["voice"]["patrol"]["label"] == "沉稳男声"
        members = household_presets.load_active(tmp_path)["members"]
        assert members == ["adult_general", "adult_female"]
    finally:
        srv.close()


def test_power_policy_reconfigure_and_board_ui_hot_reload(tmp_path):
    # 纯状态机：改阈值立即按新阈值评判，熄屏=0 时降亮也关闭
    pol = IdlePowerPolicy(dim_after=30, sleep_after=90, now=1000.0)
    pol.reconfigure(dim_after=10, sleep_after=20)
    assert pol.enabled is True
    assert pol.evaluate(now=1011.0) == "dim"
    assert pol.evaluate(now=1021.0) == "sleep"
    pol.reconfigure(dim_after=10, sleep_after=0)
    assert pol.enabled is False and pol.dim_after == 0.0
    assert pol.evaluate(now=1022.0) == "active"

    # 运行中 UI 主循环：管理台写 household.json 后 1–2 秒内热更新状态机阈值与省电策略
    household_presets.apply_preset(tmp_path, "demo", now=1700000000)
    household_presets.save_hardware_settings(tmp_path, {
        "safety": {"stove_hot_threshold": 0.5, "person_grace_sec": 30,
                   "away_return_grace_sec": 15, "ack_sec": 90},
        "power": {"idle_dim_sec": 300, "idle_sleep_sec": 500},
    })
    state_mod.reset_runtime_limits()
    ui, disp, touch = _make_ui()
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    t0 = time.time()

    def updater():
        time.sleep(0.35)
        household_presets.save_hardware_settings(tmp_path, {
            "safety": {"stove_hot_threshold": 0.68, "person_grace_sec": 36,
                       "away_return_grace_sec": 13, "ack_sec": 77},
            "power": {"idle_dim_sec": 0.2, "idle_sleep_sec": 0.6},
            "voice": {"patrol_id": "patrol_male_deep", "recipe_id": "recipe_female_clear"},
        })

    th = threading.Thread(target=updater, daemon=True)
    th.start()
    try:
        board_ui.run_ui_loop(
            ui, lambda t: str(frame),
            lambda p: {"normal": True, "hazards": [], "summary": "无异常",
                       "confidence": "高", "person_present": True},
            targets=[{"id": "stove", "label": "灶台"}],
            log_path=str(tmp_path / "events.jsonl"),
            state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
            sinks={}, need_exit=lambda: time.time() - t0 > 1.6,
            idle_dim_sec=300, idle_sleep_sec=500,
        )
    finally:
        th.join(timeout=2)

    lim = state_mod.runtime_limits()
    assert lim["STOVE_HOT_THRESHOLD"] == 0.68
    assert lim["PERSON_GRACE_SEC"] == 36.0
    assert lim["AWAY_RETURN_GRACE_SEC"] == 13.0
    assert lim["ACK_SEC"] == 77.0
    ev = _events(tmp_path / "ui_events.jsonl")
    reloaded = [e for e in ev if e.get("event") == "household_reloaded"]
    assert len(reloaded) == 1
    r = reloaded[0]
    assert r["stove_hot_threshold"] == 0.68 and r["away_return_grace_sec"] == 13.0
    assert r["idle_dim_sec"] == 0.2 and r["idle_sleep_sec"] == 0.6
    assert r["voice_patrol"] == "浑厚男声" and r["voice_recipe"] == "清亮女声"
    assert any(e.get("event") == "power_sleep" for e in ev)


def test_board_ui_hot_reload_falls_back_to_defaults_when_household_removed(tmp_path):
    household_presets.save_hardware_settings(tmp_path, {
        "safety": {"stove_hot_threshold": 0.71, "person_grace_sec": 45,
                   "away_return_grace_sec": 22, "ack_sec": 100},
        "power": {"idle_dim_sec": 20, "idle_sleep_sec": 60},
    })
    state_mod.apply_runtime_limits(stove_hot_threshold=0.71, person_grace_sec=45,
                                   away_return_grace_sec=22, ack_sec=100)
    ui, disp, touch = _make_ui()
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    t0 = time.time()

    def remover():
        time.sleep(0.25)
        (tmp_path / "household.json").unlink()

    th = threading.Thread(target=remover, daemon=True)
    th.start()
    try:
        board_ui.run_ui_loop(
            ui, lambda t: str(frame),
            lambda p: {"normal": True, "hazards": [], "summary": "无异常",
                       "confidence": "高", "person_present": True},
            targets=[{"id": "stove", "label": "灶台"}],
            log_path=str(tmp_path / "events.jsonl"),
            state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
            sinks={}, need_exit=lambda: time.time() - t0 > 1.4,
            idle_dim_sec=20, idle_sleep_sec=60,
        )
    finally:
        th.join(timeout=2)

    lim = state_mod.runtime_limits()
    assert lim == {"STOVE_HOT_THRESHOLD": 0.5, "PERSON_GRACE_SEC": 60.0,
                   "AWAY_RETURN_GRACE_SEC": 30.0, "ACK_SEC": 90.0}
    ev = _events(tmp_path / "ui_events.jsonl")
    reloaded = [e for e in ev if e.get("event") == "household_reloaded"]
    assert len(reloaded) == 1
    assert reloaded[0]["label"] == "默认参数"
    assert reloaded[0]["stove_hot_threshold"] == 0.5
    assert reloaded[0]["idle_sleep_sec"] == 90.0
