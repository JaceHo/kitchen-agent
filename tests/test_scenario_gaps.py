"""第十八轮 dev 刁钻测试（J1–J6）：用户入口、厨房计时、脏快照与边界诚实性。

J1 用户使用 case：只拍一张照片直接传路径字符串，不能逐字符拆成 25 次识别
J2 厨房时序：直接 next()（不传 now）时计时锚点必须从「报这一步」起算，不能
   沿用开火时刻 → 用户 2 分钟后才喊下一步，倒计时却已走掉 2 分钟
J3 系统时序：断电快照里的合法 JSON 超大数 1e309（解析成 inf）不能让
   restore / CookSession 抛 OverflowError 崩掉续做
J4 场景诚实性：巡检适配层 normal="不确定"/None/容器 不能当「正常」静默吞掉
   （即使 hazards 里明写干烧），person_present="false" 字符串不能当有人在
J5 系统边界：局域网短主机名（http://jetson:8081）也算本地，api_headers 不能
   把 MAP_API_KEY 的 Bearer 头发给内网板子
J6 数据治理：validate_recipes 合入门遇到候选文件截断 UTF-8 / 合法 JSON 标量
   （null/[]）必须逐行拒绝并继续合入好候选，不能整批崩溃
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from kitchen import settings  # noqa: E402
from kitchen.cooking import CookSession, inventory_from_photos  # noqa: E402
from kitchen.events import read_events  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _dish(name="计时菜", steps=("洗菜", "下锅", "收汁")):
    return {"name": name, "needs": ["鸡蛋"], "steps": list(steps),
            "mins": 5, "tags": ["家常"],
            "timers": [{"at": 1, "sec": 300}]}


# ---------- J1 单张照片路径字符串 ----------

def test_j1_single_photo_string_is_one_source_not_chars():
    seen = []

    def fake(path, **k):
        seen.append(path)
        return {"ingredients": ["鸡蛋"], "notes": ""}

    out = inventory_from_photos("fixtures/ingredients1.jpg", recognize=fake)
    assert seen == ["fixtures/ingredients1.jpg"]      # 不是 25 个字符各调一次
    assert out == {"ingredients": ["鸡蛋"], "sources": 1, "failed": 0}


def test_j1_path_object_and_empty_inputs():
    seen = []

    def fake(path, **k):
        seen.append(str(path))
        return {"ingredients": ["土豆"]}

    out = inventory_from_photos(Path("shots/a.jpg"), recognize=fake)
    assert seen == ["shots/a.jpg"] and out["sources"] == 1
    assert inventory_from_photos(None, recognize=fake) == {
        "ingredients": [], "sources": 0, "failed": 0}
    assert inventory_from_photos(123, recognize=fake)["sources"] == 0


# ---------- J2 直接 next() 的计时锚点 ----------

def test_j2_next_without_now_starts_timer_at_step_announcement(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    s = CookSession(_dish(), SINKS)
    s.start()                       # 真实时钟在 1000
    clock[0] = 1120.0               # 用户 120 秒后才喊「下一步」
    out = s.next()
    assert "计时5分钟" in out["voice"]
    assert s._armed_at[1] == pytest.approx(120.0)
    # 开火后 301 秒、但这一步才报出 181 秒：不能提前响
    assert s.tick(now=1301.0) == []
    # 1120 + 300 = 1420 才真正到点，且只响一次
    fired = s.tick(now=1421.0)
    assert len(fired) == 1 and fired[0]["at"] == 1
    assert s.tick(now=1600.0) == []


def test_j2_next_without_start_anchors_timer_at_now(monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    s = CookSession(_dish(), SINKS)
    out = s.next()                  # 没 start 直接下一步
    assert "计时5分钟" in out["voice"]
    assert s._t0 == pytest.approx(2000.0)
    assert s.tick(now=2301.0) != []  # 2000 + 300，从报步起算


# ---------- J3 快照超大数 1e309 ----------

def test_j3_inf_servings_falls_back_to_default():
    snap = json.loads('{"name": "计时菜", "idx": 0, "servings": 1e309}')
    assert snap["servings"] == float("inf")
    s = CookSession.restore(snap, [_dish()], SINKS)
    assert s.servings == 2
    assert CookSession(_dish(), SINKS, servings=1e309).servings == 2


def test_j3_inf_idx_is_clean_value_error_not_overflow():
    bad = json.loads('{"name": "计时菜", "idx": 1e309, "servings": 2}')
    with pytest.raises(ValueError, match="恢复快照损坏"):
        CookSession.restore(bad, [_dish()], SINKS)


# ---------- J4 patrol 未知布尔不当正常/有人在 ----------

@pytest.mark.parametrize("bad_normal", ["不确定", "unknown", "maybe", None, []])
def test_j4_unknown_normal_is_not_normal_and_keeps_hazard(tmp_path, bad_normal):
    calls = []

    def sink(msg):
        calls.append(msg)

    stoves = [{"scene": "灶台", "normal": bad_normal,
               "hazards": [{"item": "锅干烧", "confidence": "高", "score": 0.9}],
               "appliances": []}]
    rep = patrol(lambda t: "f", lambda f: dict(stoves[0]),
                 {"push": sink}, log_path=str(tmp_path / "ev.jsonl"),
                 targets=[KITCHEN_TARGETS[0]])
    assert rep["detail"][0]["normal"] is False
    assert rep["abnormal"] == ["灶台"]
    assert "一切正常" not in rep["summary"]
    assert calls, "未知状态 + 明写干烧必须进处置，不能静默放过"
    ev = read_events(tmp_path / "ev.jsonl")[0]
    assert ev["hazard"] == "锅干烧" and ev["score"] == 0.9


@pytest.mark.parametrize("raw_person,expected", [
    ("false", False), ("否", False), ("不在", False), ("0", False),
    ("true", True), ("是", True), (1, True),
])
def test_j4_dirty_person_present_string_normalized_at_patrol_boundary(raw_person, expected):
    now = time.time()
    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         person_absent_since=now - 600, away_since=now - 600,
                         updated_ts=now, last_risk="warn")
    verdicts = {
        "stove": {"scene": "灶台", "normal": False,
                  "hazards": [{"item": "明火离人", "confidence": "高", "score": 0.92}],
                  "appliances": [{"name": "燃气灶", "state": "running",
                                  "confidence": "高", "evidence": "蓝色火焰"}]},
        "sink": {"scene": "水槽", "normal": True, "hazards": []},
        "person": {"scene": "人", "normal": True, "hazards": [],
                   "person_present": raw_person},
    }
    rep = patrol(lambda t: t["id"], lambda f: verdicts[f], {}, targets=KITCHEN_TARGETS,
                 state=state, mode="away")
    assert rep["state"]["person_present"] is expected
    assert rep["risk"] == ("safe" if expected else "danger")


# ---------- J5 局域网短主机名不得外送 API Key ----------

@pytest.mark.parametrize("url", [
    "http://jetson:8081/v1/chat/completions",
    "http://kitchen-board:8081/v1",
    "http://localhost.:8081/v1",
    "http://mac-mini.local:8081/v1",
    "http://[::1]:8081/v1",
])
def test_j5_lan_urls_are_local_and_never_get_bearer(monkeypatch, url):
    monkeypatch.setenv("MAP_API_KEY", "sk-secret-test")
    assert settings.is_local_endpoint(url) is True
    assert "Authorization" not in settings.api_headers(url)


def test_j5_remote_endpoint_still_gets_bearer_and_public_ipv6_is_remote(monkeypatch):
    monkeypatch.setenv("MAP_API_KEY", "sk-secret-test")
    assert settings.is_local_endpoint("https://api.modelbest.cn/v1") is False
    h = settings.api_headers("https://api.modelbest.cn/v1")
    assert h["Authorization"] == "Bearer sk-secret-test"
    # 公共 IPv6 不能被「无点」规则误判成内网
    assert settings.is_local_endpoint("http://[2001:4860:4860::8888]/v1") is False
    assert settings.api_headers("http://[2001:4860:4860::8888]/v1")["Authorization"] == (
        "Bearer sk-secret-test")


# ---------- J6 合入门对坏候选行逐行拒绝不崩 ----------

def test_j6_check_rejects_non_dict_recipe():
    vr = _load("validate_recipes")
    for bad in (None, [], "x", 5, True):
        assert vr.check(bad) == "bad_recipe"


def test_j6_validate_main_skips_bad_json_and_non_dict_lines(tmp_path, monkeypatch, capsys):
    vr = _load("validate_recipes")
    cand = tmp_path / "candidates.jsonl"

    def recipe(name):
        return {"name": name, "needs": ["鸡蛋"],
                "steps": ["打散鸡蛋", "热锅倒油", "翻炒出锅"],
                "mins": 5, "tags": ["家常"]}

    good1 = json.dumps(recipe("合入测试菜一"), ensure_ascii=False).encode("utf-8")
    good2 = json.dumps(recipe("合入测试菜二"), ensure_ascii=False).encode("utf-8")
    cand.write_bytes(
        b"\n".join([
            b'{"name": "\xe8\xa5',      # 截断在汉字 UTF-8 中间
            b"null",                    # 合法 JSON 标量
            b"[1, 2]",                  # 合法 JSON 数组
            good1,
            b'{"name": "bad',           # 截断 JSON（半行）
            good2,
        ]) + b"\n"
    )
    monkeypatch.setattr(sys, "argv", ["validate_recipes.py", "--candidates", str(cand)])
    rc = vr.main()
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["candidates_seen"] == 6
    assert report["merged_total"] == report["existing"] + 2
    whys = [r["why"] for r in report["rejected"]]
    assert whys.count("bad_json") == 2
    assert whys.count("bad_recipe") == 2
