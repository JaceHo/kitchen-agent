#!/usr/bin/env python3
"""P0 1+2+3 回归：灶灵管理台 / 声光电屏反馈规范 / 硬数字真源与口径守门。

覆盖：
- feedback.CUES 规范表与 docs/FEEDBACK-SPEC.md 同步、WAV 生成、audit meta 结构；
- board_ui emit_feedback / feedback_meta / 休眠抑制 / 边框渲染 / 注入 hook；
- patrol vlm_calls 计数；
- household_presets preview/apply/restore/备份预览/runtime_settings；
- console HTTP：5 Tab 页面、dashboard、recipes coverage、notify、presets、模拟器升级链、导出、token；
- scripts/metrics_report.py 真值与 scripts/claims_lint.py 守门。
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, console, feedback, household_presets, notifier, patrol as patrol_mod, state as state_mod  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_runtime_limits():
    state_mod.reset_runtime_limits()
    yield
    state_mod.reset_runtime_limits()


def _load_test_board_ui():
    spec = importlib.util.spec_from_file_location("_tbu_for_p0", ROOT / "tests" / "test_board_ui.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- feedback spec
def test_feedback_spec_and_doc_in_sync():
    keys = ["wake", "recognized", "warn", "unknown", "danger", "ack", "mode_away", "mode_home", "timer_due"]
    assert list(feedback.CUES) == keys
    assert len(feedback.spec_rows()) == len(keys)
    doc = (ROOT / "docs" / "FEEDBACK-SPEC.md").read_text(encoding="utf-8")
    for k in keys:
        assert f"`{k}`" in doc, k
    for row in feedback.spec_rows():
        assert row["screen"] in doc, row
        assert row["voice"] in doc, row
        assert str(row["screen_ms"]) in doc
    assert feedback.resolve_cue("ready").key == "wake"
    assert feedback.cue_for_risk("danger").key == "danger"
    assert feedback.cue_for_risk("safe") is None
    assert feedback.resolve_cue("nope") is None


def test_feedback_write_tone_wav_and_audit_meta(tmp_path):
    path = tmp_path / "tone.wav"
    out = feedback.write_tone_wav(path, feedback.CUES["danger"].sound_tones)
    assert out == str(path) and path.exists()
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == 16000
        assert w.getnframes() > 1000
    meta = feedback.CUES["mode_away"].audit_meta(source="button", voice="好，离开厨房我也继续盯着灶台。")
    assert meta["cue"] == "mode_away" and meta["color"] == "#6eb4ff"
    assert meta["light"] == {"pulses": 1, "on_s": 0.22, "off_s": 0.0}
    assert meta["source"] == "button" and meta["voice"].startswith("好，离开厨房")
    assert "screen_ms" in meta and "sound" in meta


# ---------------------------------------------------------------- board_ui feedback
def test_board_ui_emit_feedback_hooks_and_meta():
    sounds, lights = [], []
    ui = board_ui.KitchenUI(_maix=None, feedback_sound_fn=sounds.append, feedback_light_fn=lights.append)
    ev = ui.emit_feedback("danger", source="test", voice="灶台危险，立刻处理！")
    assert ev and ev["cue"] == "danger"
    assert ui.feedback_active["cue"] == "danger" and ui.feedback_until > time.time()
    assert [c.key for c in sounds] == ["danger"]
    assert [c.key for c in lights] == ["danger"]
    assert ui.emit_feedback("does_not_exist") is None
    meta = ui.feedback_meta("ack", source="button")
    assert meta["cue"] == "ack" and meta["color"] == "#46d39a"
    assert ui.feedback_meta("nope") is None
    payload = ui.feedback_payload()
    assert len(payload["spec"]) == 9
    assert payload["events"][-1]["cue"] == "danger"


def test_board_ui_feedback_suppressed_while_sleeping():
    sounds, lights = [], []
    ui = board_ui.KitchenUI(_maix=None, feedback_sound_fn=sounds.append, feedback_light_fn=lights.append)
    ui.power_sleeping = True
    ev = ui.emit_feedback("wake", source="test")
    assert ev and ev["cue"] == "wake"
    assert ui.feedback_active is None
    assert sounds == [] and lights == []
    # 休眠清空 active，并推进灯代际取消闪灯线程
    ui.power_sleeping = False
    ui.emit_feedback("danger", source="test")
    assert ui.feedback_active is not None
    gen_before = ui._feedback_light_gen
    ui._aux_light_probed = True
    ui.enter_sleep_screen()
    assert ui.feedback_active is None
    assert ui._feedback_light_gen > gen_before
    assert ui.power_state == "sleep" and ui.power_sleeping is True


def test_board_ui_feedback_border_drawn_without_layout_change(tmp_path):
    tbu = _load_test_board_ui()
    ui, _ = tbu._make_ui(tmp_path)
    ui.render()
    rects_before = list(ui._disp.last.rects)
    ui.feedback_active = {"cue": "danger"}
    ui.feedback_until = time.time() + 5
    ui.render()
    c = ui._disp.last
    border = [(0, 0, 640, 4), (0, 476, 640, 4), (0, 0, 4, 480), (636, 0, 4, 480)]
    colors = [r[4] for r in c.rects]
    for b in border:
        assert b in [r[:4] for r in c.rects], b
    assert any(col == (235, 84, 92) for col in colors)
    # 原按钮几何不变（只加边框，不挪布局）
    assert len(c.rects) == len(rects_before) + 4


# ---------------------------------------------------------------- patrol vlm_calls
def test_patrol_records_vlm_calls_and_prefilter(tmp_path):
    from PIL import Image

    img = tmp_path / "static.jpg"
    Image.new("RGB", (64, 64), (10, 120, 30)).save(img, "JPEG")
    from kitchen.prefilter import PrefilterState

    gate = PrefilterState(threshold=6.0)
    calls = []

    def analyze(frame):
        calls.append(frame)
        return {"scene": "灶台", "normal": True, "hazards": [],
                "appliances": [{"name": "燃气灶", "state": "开", "confidence": 0.9}],
                "person_present": False}

    targets = [{"id": "stove", "label": "灶台"}, {"id": "person", "label": "人在场"}]
    st = state_mod.KitchenState(mode="away")
    r1 = patrol_mod.patrol(lambda t: str(img), analyze, {}, targets=targets,
                           state=st, mode="away", prefilter=gate)
    st2 = r1.pop("next_state")
    r2 = patrol_mod.patrol(lambda t: str(img), analyze, {}, targets=targets,
                           state=st2, mode="away", prefilter=gate)
    assert r1["vlm_calls"] == 1
    assert r2["vlm_calls"] == 0
    assert len(calls) == 1
    assert r1["prefilter"]["analyzed"] == 2 and r1["prefilter"]["skipped"] == 0
    assert r2["prefilter"]["skipped"] == 2


# ---------------------------------------------------------------- household presets
def test_household_presets_apply_preview_backup_restore(tmp_path):
    assert household_presets.get_preset("demo")["label"] == "演示"
    cur0 = household_presets.current_state(tmp_path)
    assert cur0["active"] is None and cur0["backup_preview"] is None
    pv = household_presets.preview(tmp_path, "demo")
    assert pv["preset"]["id"] == "demo"
    assert not (tmp_path / "household.json").exists(), "预览不应写盘"

    res = household_presets.apply_preset(tmp_path, "demo", now=1700000000)
    assert res["ok"] is True and res["active"]["id"] == "demo"
    rs = household_presets.runtime_settings(tmp_path)
    assert rs["preset_id"] == "demo"
    assert rs["safety"]["stove_hot_threshold"] == 0.5
    assert rs["safety"]["person_grace_sec"] == 30.0
    assert rs["safety"]["away_return_grace_sec"] == 15.0
    assert rs["safety"]["ack_sec"] == 90.0
    assert rs["power"] == {"idle_dim_sec": 15.0, "idle_sleep_sec": 45.0}
    assert rs["voice"]["patrol"]["instruction"] and rs["voice"]["recipe"]["instruction"]
    assert (tmp_path / "diet_profile.json").exists() and (tmp_path / "resume.json").exists()

    # 第二套：备份预览应显示上一套 active 名称，而不是读错字段变默认
    household_presets.apply_preset(tmp_path, "family3", now=1700000001)
    cur = household_presets.current_state(tmp_path)
    assert cur["has_backup"] is True
    assert cur["backup_preview"]["preset_id"] == "demo"
    assert cur["backup_preview"]["label"] == "演示"
    out = household_presets.restore_previous(tmp_path, now=1700000002)
    assert out["ok"] is True and out["current"]["active"]["id"] == "demo"


# ---------------------------------------------------------------- console HTTP
class _Server:
    def __init__(self, data_dir, *, token="", now_fn=None):
        self.srv = console.make_server("127.0.0.1", 0, data_dir=data_dir,
                                       recipes_path=ROOT / "kitchen" / "recipes.json",
                                       now_fn=now_fn, token=token)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path, headers=None):
        req = urllib.request.Request(self.url(path), headers=headers or {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, r.read()

    def post(self, path, obj, headers=None):
        data = json.dumps(obj or {}).encode("utf-8")
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.url(path), data=data, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def test_console_http_tabs_dashboard_recipes_notify_and_exports(tmp_path):
    srv = _Server(tmp_path, now_fn=lambda: 1766380000.0)
    try:
        st, _, body = srv.get("/")
        html = body.decode("utf-8")
        assert st == 200 and "灶灵" in html
        for tab in ("今日看板", "场景预设", "菜谱与食材", "通知与硬件", "模拟灶灵"):
            assert tab in html, tab
        assert "<script src=" not in html and "cdn." not in html.lower()

        st, _, body = srv.get("/api/dashboard")
        d = json.loads(body)
        assert st == 200 and d["patrol_rounds"] == 0 and d["has_audit"] is False
        assert set(d["risk_by_level"]) == {"warn", "danger", "unknown"}
        assert "chain" in d and d["chain"]["ok"] is True

        st, _, body = srv.get("/api/recipes")
        r = json.loads(body)
        assert r["total"] == 163
        assert r["pool"] == 82 and r["covered"] == 82 and r["coverage_ratio"] == 1.0
        assert r["file_bytes"] > 50000 and r["items"]

        st, _, body = srv.get("/api/recipes?q=" + urllib.parse.quote("西红柿"))
        rq = json.loads(body)
        assert rq["matched"] >= 1 and all("西红柿" in x["name"] or any("西红柿" in n for n in x["needs"]) for x in rq["items"])

        st, _, body = srv.get("/api/notify")
        n = json.loads(body)
        assert len(n["feedback_spec"]) == 9
        assert {c["id"] for c in n["channels"]} >= {"feishu", "serverchan", "wxpusher", "wecom"}
        assert "WX_SENDKEY=" not in json.dumps(n)  # 不暴露密钥
        assert "FEISHU_APP_SECRET=" not in json.dumps(n)

        st, headers, body = srv.get("/api/export.csv")
        assert body.startswith(b"\xef\xbb\xbf")
        text = body.decode("utf-8-sig")
        first = text.splitlines()[0]
        assert first == "record_type,date,time,ts,kind,action,title,summary,risk,dish,hash,meta_json"
        st, _, body = srv.get("/api/export.html")
        d2 = json.loads(body) if False else body.decode("utf-8")
        assert "灶灵" in d2 and "<html" in d2.lower()
    finally:
        srv.close()


def test_console_notify_test_uses_feishu_and_never_leaks_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("WX_CHANNEL", "feishu")
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test_only")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test_only")
    monkeypatch.setenv("FEISHU_OPEN_ID", "ou_test_only")
    calls = []
    monkeypatch.setattr(notifier, "send_wechat",
                        lambda channel=None, title="", content="":
                        calls.append((channel, title, content)) or True)
    srv = _Server(tmp_path, now_fn=lambda: 1766380000.0)
    try:
        st, _, body = srv.get("/api/notify")
        n = json.loads(body)
        assert n["channel"] == "feishu"
        feishu = next(c for c in n["channels"] if c["id"] == "feishu")
        assert feishu["ready"] is True and feishu.get("default") is True
        raw = json.dumps(n, ensure_ascii=False)
        assert "cli_test_only" not in raw and "secret_test_only" not in raw
        assert "ou_test_only" not in raw

        st, out = srv.post("/api/notify/test", {})
        assert st == 200 and out["ok"] is True and out["channel"] == "feishu"
        assert calls and calls[0][0] == "feishu" and "通知自检" in calls[0][1]

        # 未配置/不支持的通道如实失败，不伪装已发送
        st, out = srv.post("/api/notify/test", {"channel": "wecom"})
        assert st == 400 and out["ok"] is False
        monkeypatch.delenv("FEISHU_OPEN_ID", raising=False)
        st, out = srv.post("/api/notify/test", {"channel": "feishu"})
        assert st == 400 and out["ok"] is False
    finally:
        srv.close()


def test_console_presets_simulator_and_export_with_audit(tmp_path):
    now = [1766380000.0]
    srv = _Server(tmp_path, now_fn=lambda: now[0])
    try:
        st, _, body = srv.get("/api/presets")
        ids = [p["id"] for p in json.loads(body)["presets"]]
        assert ids == ["family3", "elder", "kids", "solo", "demo"]

        st, out = srv.post("/api/presets/preview", {"preset": "demo"})
        assert st == 200 and out["preset"]["id"] == "demo"
        st, out = srv.post("/api/presets/apply", {"preset": "demo"})
        assert st == 200 and out["ok"] is True
        assert (tmp_path / "household.json").exists()

        st, _, body = srv.get("/api/sim")
        sim = json.loads(body)
        assert sim["limits"]["stove_hot_threshold"] == 0.5
        assert sim["limits"]["away_return_grace_sec"] == 15.0
        assert sim["preset"]["id"] == "demo"

        st, sim = srv.post("/api/sim/action", {"action": "stove_on"})
        assert st == 200 and sim["ok"] and sim["stove_hot"] > 0.5
        st, sim = srv.post("/api/sim/action", {"action": "leave"})
        assert sim["mode"] == "away" and sim["risk"] in ("warn", "unknown")
        st, sim = srv.post("/api/sim/action", {"action": "advance", "seconds": 30})
        assert sim["risk"] == "danger" and sim["cue"] == "danger"
        assert set(sim["actions"]) == {"screen_alert", "voice_callout", "push"}

        st, sim = srv.post("/api/sim/action", {"action": "ack"})
        assert sim["acked"] is True and sim["risk"] == "safe"
        st, sim = srv.post("/api/sim/action", {"action": "what_to_eat",
                                               "ingredients": "西红柿,鸡蛋"})
        assert "西红柿炒鸡蛋" in sim["reply"]
        assert sim["cue"] == "recognized"
        # 模拟器绝不写真实审计链
        assert not (tmp_path / "audit.jsonl").exists()

        st, out = srv.post("/api/presets/restore", {})
        assert st == 200 and out["ok"] is True

        # 写一条真实审计记录，验证 dashboard/CSV/HTML 聚合不崩
        from kitchen.audit_log import AuditLog
        AuditLog(tmp_path / "audit.jsonl").record("patrol", "ack", title="我在这里",
                                                  summary="测试确认", meta={"risk": "safe"})
        st, _, body = srv.get("/api/dashboard")
        d = json.loads(body)
        assert d["has_audit"] is True and d["chain"]["ok"] is True and d["chain"]["count"] >= 1
        assert "recent_events" in d and "diet" in d and "device" in d
        st, _, body = srv.get("/api/export.csv")
        assert "我在这里" in body.decode("utf-8-sig")
    finally:
        srv.close()


def test_console_token_enforced(tmp_path):
    srv = _Server(tmp_path, token="s3cret")
    try:
        with pytest.raises(urllib.error.HTTPError) as ei:
            srv.get("/api/dashboard")
        assert ei.value.code == 401
        st, _, body = srv.get("/api/dashboard", headers={"X-Console-Token": "s3cret"})
        assert st == 200 and "patrol_rounds" in json.loads(body)
        st, _, body = srv.get("/api/dashboard?token=s3cret")
        assert st == 200
    finally:
        srv.close()


# ---------------------------------------------------------------- metrics + claims lint
def test_metrics_report_recomputes_hard_numbers():
    spec = importlib.util.spec_from_file_location("metrics_report", ROOT / "scripts" / "metrics_report.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    metrics = mod._metrics()
    r = metrics["recipes"]
    assert r["total"] == 163 and r["coverage"]["pool"] == 82 and r["coverage"]["covered"] == 82
    assert r["coverage"]["ratio"] == 1.0 and r["coverage"]["pass"] is True
    assert r["demo_high_freq"]["ok"] == 20 and not r["demo_high_freq"]["gap"]
    assert metrics["board_runtime"]["app"]["vm_rss_kb"] > 10000
    assert metrics["board_runtime"]["recommend"]["runs"] == 90
    pfs = {x["label"]: x for x in metrics["prefilter"]["runs"]}
    assert pfs["bench"]["save_pct"] == 58.3 and pfs["stove_view"]["save_pct"] == 75.0
    assert metrics["power"]["wake_preview_ms"]["touch"] == 156
    assert metrics["power"]["wake_preview_ms"]["voice"] == 267
    assert metrics["map_latency"]["ok"] == 3 and metrics["map_latency"]["max_s"] == 1.62
    assert metrics["feedback"]["cues"] == 9
    md = mod._md(metrics)
    assert "预筛节省率" in md and "闲时省电" in md and "离开厨房" in md
    assert not re.search(r"\b(1595|1650|1685)\b", md)


def test_claims_lint_guards_new_rules_and_repo_passes():
    spec = importlib.util.spec_from_file_location("claims_lint", ROOT / "scripts" / "claims_lint.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    base = {}
    for rel in mod.CLAIM_FILES:
        fp = ROOT / rel
        if fp.exists():
            base[rel] = fp.read_text(encoding="utf-8")
    bad = dict(base)
    bad["README.md"] = base["README.md"] + "\n全量 1595 例通过；离家盯灶\n"
    res = mod.lint_texts(bad)
    kinds = {v["kind"] for v in res["violations"]}
    assert "banned" in kinds and not res["ok"]
    matches = " ".join(v["match"] for v in res["violations"])
    assert "1595" in matches and "离家" in matches
    # 否定语境不误报（「不写成离家」）
    ok_text = dict(base)
    ok_text["README.md"] = base["README.md"] + "\n对外不写成「离家」。\n"
    assert not mod.lint_texts(ok_text)["violations"]
    # 旧测试数 vs metrics.json
    stale = mod.lint_test_counts({"README.md": "全量收集 1685 例"}, 1842)
    assert stale and stale[0]["kind"] == "stale_number"
    assert mod.lint_test_counts({"README.md": "全量收集 1842 例"}, 1842) == []
    repo = mod.lint(ROOT)
    assert repo["ok"] is True, repo["violations"][:5]


# ---------------------------------------------------------------- unified deploy
def test_deploy_zaoling_covers_all_components_and_is_idempotent():
    import os
    import subprocess

    script = ROOT / "scripts" / "deploy_zaoling.sh"
    assert script.exists() and os.access(script, os.X_OK)
    subprocess.run(["bash", "-n", str(script)], check=True)
    text = script.read_text(encoding="utf-8")
    for needle in (
        "rsync",
        "board_app/",
        "/maixapp/zaoling",
        'LEGACY_APP_DIR="/maixapp/kitchen-agent"',
        'LEGACY_CONFIG_DIR="/root/.config/kitchen-agent"',
        "MIGRATED_APP_DIR",
        "MIGRATED_CONFIG_DIR",
        "systemctl disable --now kitchen-console.service kitchen-photo-inbox.service",
        "systemctl disable --now '${PHOTO_SERVICE}'",
        'APP_ID="kitchen_agent"',
        "APPS_DIR}/${APP_ID}",
        "zaoling-console.service",
        "zaoling-photo-inbox.service",
        "systemctl enable '${CONSOLE_SERVICE}'",
        "REPORTS_OK",
        "/api/report/daily.md",
        "/api/export.html?limit=1",
        "systemctl restart '${CONSOLE_SERVICE}'",
        "Restart=always",
        "switch_app",
        "fn('kitchen_agent')",
        "CONSOLE_OK",
        "PHOTO_INBOX_OK",
        "CAPTURE_PAGE_OK",
        "/api/photo/health",
        "/capture",
        "--apply",
    ):
        assert needle in text, needle
    # 统一站：旧 8765 独立服务只退役，不再安装/启用/保留 ExecStart
    assert "systemctl enable --now '${CONSOLE_SERVICE}' '${PHOTO_SERVICE}'" not in text
    assert "systemctl restart '${CONSOLE_SERVICE}' '${PHOTO_SERVICE}'" not in text
    assert "ExecStart=${CONFIG_DIR}/run_photo_inbox.sh" not in text
    # 每次 apply 都可替换：先 stop/占端口清理，再 enable --now + restart
    assert "ss -ltnp" in text and "kill" in text
    wrapper = (ROOT / "scripts" / "deploy_qa.sh").read_text(encoding="utf-8")
    assert "deploy_zaoling.sh" in wrapper and "exec" in wrapper
