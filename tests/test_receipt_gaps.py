"""第十七轮 dev 刁钻测试（I1–I6）：回执、断点续跑与脏标量接缝。

I1 数据管线：断点续抓遇候选文件半行/截断 UTF-8 不能崩，新候选不黏坏尾行
I2 用户使用 case：VLM 首答合法 JSON 但缺 ingredients 键 → 必须走严格重试，不能
   当「0 食材成功」且 failed 账记 0
I3 系统时序：多模态融合遇 name/audio kind 类型漂移（list/dict）不得崩整轮巡检
I4 用户旅程：断电快照 done:"false" 不能当 True 谎报做好了；布尔/脏份量按 2 人份
I5 系统回执：推送 HTTP 200 但业务 code 非 0 不算成功；回放脏 null/数字字段不崩
I6 数据治理：候选菜谱 timers 越界/0 秒/重复/布尔/非列表必须过不了守门
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import kitchen.notifier as notifier  # noqa: E402
from kitchen import cooking  # noqa: E402
from kitchen.cooking import (CookSession, inventory_from_photos,  # noqa: E402
                             load_recipes, recognize_ingredients)
from kitchen.events import Event  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.perception import fuse  # noqa: E402
from kitchen.replay import replay  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _dish(name="续做菜", steps=("一", "二", "三")):
    return {"name": name, "needs": ["鸡蛋"], "steps": list(steps),
            "mins": 5, "tags": ["家常"]}


# ---------- I1 候选文件断点续抓 ----------

def test_i1_load_done_names_skips_truncated_utf8_and_bad_rows(tmp_path):
    fr = _load("fetch_recipes")
    p = tmp_path / "candidates.jsonl"
    good = json.dumps({"name": "西红柿炒鸡蛋", "steps": ["切", "炒", "出"]},
                      ensure_ascii=False).encode("utf-8")
    p.write_bytes(
        good + b"\n"
        + b'{"name": "\xe8\xa5'                 # 截断在汉字 UTF-8 中间
        + b"\n[1, 2, 3]\n"
        + b'{"name": "   "}\n'
        + json.dumps({"name": "鸡蛋饼"}, ensure_ascii=False).encode("utf-8") + b"\n"
    )
    assert fr._load_done_names(p) == {"西红柿炒鸡蛋", "鸡蛋饼"}


def test_i1_fetch_main_resumes_after_truncated_tail(tmp_path, monkeypatch):
    fr = _load("fetch_recipes")
    out = tmp_path / "candidates.jsonl"
    old = {"name": "旧菜", "needs": ["鸡蛋"], "steps": ["一二", "三四", "五六"],
           "mins": 5, "tags": ["家常"], "timers": []}
    # 末尾一行写到一半（无换行），模拟上次进程断电
    out.write_bytes(json.dumps(old, ensure_ascii=False).encode("utf-8")
                    + b'\n{"name": "\xe6\x96\xb0')
    csv_path = tmp_path / "src.csv"
    csv_path.write_text("菜名,做法\n旧菜,文本\n新菜,文本\n", encoding="utf-8")
    monkeypatch.setattr(fr, "CSV_PATH", csv_path)
    monkeypatch.setattr(fr, "pick_texts",
                        lambda rows: {"旧菜": "文本旧", "新菜": "文本新"})
    monkeypatch.setattr(fr, "structure",
                        lambda name, text: {**old, "name": name})
    monkeypatch.setattr(sys, "argv", ["fetch_recipes.py", "--out", str(out)])
    assert fr.main() == 0

    parsed = []
    for bline in out.read_bytes().splitlines():
        try:
            parsed.append(json.loads(bline.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    assert [r["name"] for r in parsed] == ["旧菜", "新菜"]


# ---------- I2 首答合法 JSON 缺 ingredients 键 ----------

def test_i2_wrong_schema_then_strict_retry_recovers(monkeypatch):
    prompts = []
    answers = iter(['{"foo": 1}', '{"ingredients":["鸡蛋"],"notes":"重试成功"}'])

    def fake(path, prompt, api, model, max_tokens, temperature, timeout):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(cooking, "_ask_vision", fake)
    out = recognize_ingredients("/tmp/x.jpg", api="http://unused/v1", model="m")
    assert out["ingredients"] == ["鸡蛋"]
    assert out["notes"] == "重试成功"
    assert len(prompts) == 2 and prompts[1] == cooking.PROMPT_RECOGNIZE_STRICT


def test_i2_wrong_schema_twice_is_parse_failed_and_counted(monkeypatch):
    monkeypatch.setattr(cooking, "_ask_vision", lambda *a, **k: '{"foo": 1}')
    out = recognize_ingredients("/tmp/x.jpg", api="http://unused/v1", model="m")
    assert out["ingredients"] == [] and out["notes"] == "解析失败"
    inv = inventory_from_photos(["/tmp/a.jpg", "/tmp/b.jpg"],
                                api="http://unused/v1", model="m")
    assert inv["sources"] == 2 and inv["failed"] == 2
    assert inv["ingredients"] == []


# ---------- I3 融合脏类型（unhashable） ----------

def test_i3_fuse_unhashable_name_and_audio_kind_does_not_crash():
    fused = fuse(
        [{"name": ["燃气灶"], "state": "running", "confidence": "高"},
         {"name": {"x": 1}, "state": "running", "confidence": "高"},
         {"name": "燃气灶", "state": "running", "confidence": "高"}],
        [{"kind": ["hum"], "confidence": "低"},
         {"kind": {"k": "hum"}, "confidence": "低"},
         {"kind": " flame ", "confidence": "高"}],
    )
    assert fused["states"]["燃气灶"]["state"] == "running"
    assert fused["hot"] == pytest.approx(0.95)
    assert [h["kind"] for h in fused["heard"]] == ["flame"]


def test_i3_patrol_dirty_appliance_name_keeps_other_heat_evidence(tmp_path):
    log = tmp_path / "i3.jsonl"
    state = KitchenState(last_risk="safe")

    def cap(t):
        return t["id"]

    def ana(frame):
        if frame == "stove":
            return {"scene": "灶台", "normal": False, "hazards": [
                        {"item": "明火", "confidence": "高", "score": 0.9}],
                    "appliances": [
                        {"name": ["燃气灶"], "state": "running", "confidence": "高"},
                        {"name": "燃气灶", "state": "running", "confidence": "高"}]}
        return {"scene": "人", "normal": True, "person_present": False}

    rep = patrol(cap, ana, SINKS, log_path=str(log), state=state,
                 targets=[KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]])
    assert rep["fused"]["states"]["燃气灶"]["state"] == "running"
    assert rep["state"]["stove_hot"] == pytest.approx(0.95)
    assert rep["risk"] in ("warn", "danger")


# ---------- I4 快照 done 字符串/布尔份量 ----------

def test_i4_restore_string_false_done_not_true():
    d = _dish()
    r = CookSession.restore({"name": "续做菜", "idx": 1, "done": "false",
                             "servings": True}, [d], SINKS)
    assert r.done is False and r.servings == 2
    r0 = CookSession.restore({"name": "续做菜", "idx": 1, "done": "0"}, [d], SINKS)
    assert r0.done is False
    r1 = CookSession.restore({"name": "续做菜", "idx": 1, "done": "true"}, [d], SINKS)
    assert r1.done is True
    rbad = CookSession.restore({"name": "续做菜", "idx": 1, "done": "坏值"},
                               [d], SINKS)
    assert rbad.done is False


@pytest.mark.parametrize("bad", [None, "abc", True, 2.5])
def test_i4_constructor_dirty_servings_fall_back_to_two(bad):
    s = CookSession(_dish(), SINKS, servings=bad)
    assert s.servings == 2


def test_i4_constructor_valid_servings_keep_old_rules():
    assert CookSession(_dish(), SINKS, servings=0).servings == 1
    assert CookSession(_dish(), SINKS, servings="3").servings == 3


# ---------- I5 回执真实性：推送业务码 + 回放脏字段 ----------

def test_i5_serverchan_http200_business_error_is_not_success(monkeypatch):
    monkeypatch.setenv("WX_SENDKEY", "TESTKEY")
    monkeypatch.setattr(notifier, "_post",
                        lambda url, payload: {"code": 40001, "message": "bad key"})
    assert notifier.send_wechat(channel="serverchan", title="t",
                                content="c") is False
    monkeypatch.setattr(notifier, "_post",
                        lambda url, payload: {"code": 0, "message": "", "data": {}})
    assert notifier.send_wechat(channel="serverchan", title="t",
                                content="c") is True


def test_i5_wxpusher_business_code_and_garbage_receipt(monkeypatch):
    monkeypatch.setenv("WXPUSHER_APP_TOKEN", "tok")
    monkeypatch.setenv("WXPUSHER_UID", "uid")
    monkeypatch.setattr(notifier, "_post",
                        lambda url, payload: {"code": 1001, "msg": "bad uid"})
    assert notifier.send_wechat(channel="wxpusher", title="t",
                                content="c") is False
    monkeypatch.setattr(notifier, "_post",
                        lambda url, payload: {"code": 1000, "msg": "ok"})
    assert notifier.send_wechat(channel="wxpusher", title="t",
                                content="c") is True
    monkeypatch.setattr(notifier, "_post", lambda url, payload: None)
    assert notifier.send_wechat(channel="wxpusher", title="t",
                                content="c") is False


def test_i5_replay_tolerates_null_and_numeric_receipt_fields(tmp_path, capsys):
    log = tmp_path / "dirty_ota.jsonl"
    rows = [
        {"ts": 1.0, "source": None, "position": None, "scene": None,
         "hazard": None, "confidence": None, "score": "bad",
         "prev_hash": None, "hash": None},
        {"ts": 2.0, "source": 123, "position": 456, "scene": "灶",
         "hazard": "干烧", "confidence": "高", "score": 0.9,
         "prev_hash": 0, "hash": 789},
    ]
    log.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                           for r in rows), encoding="utf-8")
    got = replay(log, verbose=True)
    assert len(got) == 2
    assert got[1]["hazard"] == "干烧" and got[1]["tier"] == "high"
    assert all(isinstance(r["hash"], str) for r in got)
    assert "干烧" in capsys.readouterr().out


# ---------- I6 菜谱 timers 守门 ----------

def _good_recipe() -> dict:
    return {"name": "新菜", "needs": ["西红柿", "鸡蛋"],
            "steps": ["西红柿切块，鸡蛋打散", "下锅翻炒", "翻炒出锅"],
            "mins": 10, "tags": ["家常"], "timers": [{"at": 1, "sec": 60}]}


@pytest.mark.parametrize("timers", [
    {"at": 1, "sec": 5},
    "bad",
    [None],
    [{"at": 9, "sec": 5}],
    [{"at": 0, "sec": 5}],
    [{"at": True, "sec": 5}],
    [{"at": 1, "sec": 0}],
    [{"at": 1, "sec": -5}],
    [{"at": 1, "sec": True}],
    [{"at": 1, "sec": "5"}],
    [{"at": 1, "sec": float("nan")}],
    [{"at": 1, "sec": float("inf")}],
    [{"at": 1, "sec": 5}, {"at": 1, "sec": 6}],
    [{"at": 1, "sec": 5, "say": 123}],
])
def test_i6_validator_rejects_bad_timers(timers):
    vr = _load("validate_recipes")
    r = _good_recipe()
    r["timers"] = timers
    assert vr.check(r) == "bad_timers", vr.check(r)


def test_i6_valid_timers_and_existing_library_pass():
    vr = _load("validate_recipes")
    r = _good_recipe()
    r["timers"] = [{"at": 2, "sec": 90, "say": "该翻面了"}]
    assert vr.check(r) == ""
    assert all(vr.check(x) == "" for x in load_recipes())