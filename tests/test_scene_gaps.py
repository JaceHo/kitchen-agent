"""第十四轮·脏输入与现场漂移 O1–O6（2026-12-20）：按真实现场会遇到的六种意外走，dev mode。

不连模型、不依赖 :8081，全部确定性可复算。

O1 场景「弱模型输出内层类型漂移」：hazards=["干烧"] / appliances=["燃气灶"] /
   ingredients=null/5/[null,3,{}] → patrol/summarize/fuse/recognize 不得连环崩
O2 场景「换标签/英文目标集」：targets id=stove/person 但 label 非中文默认值时，
   状态机必须按 id 取判定（旧实现落空 → person 默认 present → danger 判 safe）
O3 用户旅程「手机竖拍补拍冰箱」：EXIF Orientation=6/8 横躺像素要先旋正再压缩
O4 用户故事「断电重启续做」：快照必须带回份量（4 人份重启不变 2 人份）+ 旧快照兼容
O5 厨房时序「跨日晨报遇脏事件行」：ts 为字符串/null、hazard 非字符串 → 简报不崩
O6 系统时序「OTA 后回放」：replay 遇新字段/缺字段/脏 score/非 dict 行照常出行
"""
import json
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.camera import prepare_frame  # noqa: E402
from kitchen.cooking import (CookSession, _norm, merge_inventory,  # noqa: E402
                             recognize_ingredients)
from kitchen.events import Event, append_event, read_events  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol, summarize  # noqa: E402
from kitchen.perception import fuse  # noqa: E402
from kitchen.replay import replay  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.vision import parse_verdict  # noqa: E402

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


# ---------- O1 弱模型输出内层类型漂移 ----------

def test_o1_string_hazards_from_model_flow_through_without_crash():
    """模型把 hazards 写成字符串数组：解析成低置信条目，摘要与巡检都不崩。"""
    v = parse_verdict('{"scene":"灶台","hazards":["锅具干烧"],'
                      '"appliances":["燃气灶"],"normal":false,"summary":"x"}')
    assert v["hazards"] == [{"item": "锅具干烧", "confidence": "低",
                             "evidence": "", "action": "", "score": 0.3}]
    assert v["appliances"] == []                    # 字符串器具无状态可依，丢弃
    rep = summarize([dict(v, target_label="灶台")])
    assert "灶台锅具干烧" in rep

    # analyze_fn 直接吐脏 hazards（绕过 parse_verdict 的旧夹具/板上适配层）
    def raw_analyze(_frame):
        return {"scene": "k", "hazards": ["锅具干烧"], "normal": False,
                "appliances": [], "summary": "s"}

    r = patrol(lambda t: "f.jpg", raw_analyze, {},
               targets=[KITCHEN_TARGETS[0]])
    assert r["points"] == 1 and r["abnormal"] == ["灶台"]
    assert "锅具干烧" in r["summary"]


def test_o1_non_dict_appliances_do_not_crash_fuse_and_patrol():
    """appliances 混入字符串条目：fuse 跳过脏条目，真证据照常算热。"""
    fused = fuse(["燃气灶",
                  {"appliance": "电磁炉", "state": "running", "confidence": "高"}])
    assert fused["hot"] == 0.95 and "电磁炉" in fused["states"]

    now = time.time()
    state = KitchenState(mode="home", stove_hot=0.0, person_present=False,
                         person_absent_since=now - 120, updated_ts=now)
    targets = [KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]]

    def raw_apply(frame):
        if frame == "person":
            return {"normal": False, "hazards": [], "appliances": []}
        return {"normal": False, "hazards": [],
                "appliances": ["燃气灶",
                               {"appliance": "燃气灶", "state": "running",
                                "confidence": "高"}]}

    r = patrol(lambda t: "person" if t["id"] == "person" else "stove",
               raw_apply, {}, state=state, targets=targets)
    assert r["state"]["stove_hot"] == 0.95         # 真证据没被脏条目拖死
    assert r["risk"] == "danger"


@pytest.mark.parametrize("raw,items", [
    ('{"ingredients": null}', []),                 # 旧实现 TypeError 崩
    ('{"ingredients": 5}', []),
    ('{"ingredients": {"西红柿": 1}}', []),
    ('{"ingredients": [null, 3, {"a": 1}, " 鸡蛋 "]}', ["3", "鸡蛋"]),
])
def test_o1_recognize_ingredients_hostile_shapes(monkeypatch, raw, items):
    from kitchen import cooking
    monkeypatch.setattr(cooking, "_ask_vision", lambda *a, **k: raw)
    out = recognize_ingredients("/tmp/x.jpg", api="http://unused/v1", model="m")
    assert out["ingredients"] == items             # 没有 "None"/"{'a': 1}" 假食材


def test_o1_merge_inventory_and_norm_drop_none():
    assert _norm(None) == ""
    assert merge_inventory(["番茄"], [None, "", "土豆"]) == ["西红柿", "土豆"]


# ---------- O2 换标签/英文目标集：状态机必须按 id 取判定 ----------

def _label_agnostic_analyze(frame):
    if frame == "person":
        return {"scene": "k", "normal": False, "hazards": [],
                "appliances": []}
    return {"scene": "k", "normal": True, "hazards": [],
            "appliances": [{"appliance": "燃气灶", "state": "running",
                            "confidence": "高"}]}


_CUSTOM_TARGETS = [
    {"id": "stove", "label": "Gas Stove", "goal": "burner"},
    {"id": "person", "label": "Person", "goal": "who"},
]


def test_o2_custom_labels_keep_safety_state_machine_truthful():
    """英文/自定义 label 的板子：无人 + 灶热 + away 必须判 danger（旧实现判 safe）。"""
    now = time.time()
    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=now - 120, updated_ts=now, last_risk="warn")
    r = patrol(lambda t: "person" if t["id"] == "person" else "stove",
               _label_agnostic_analyze, {}, state=state, mode="away",
               targets=_CUSTOM_TARGETS)
    assert r["state"]["person_present"] is False   # 旧实现默认 True
    assert r["state"]["stove_hot"] == 0.95         # 灶热真的进了状态机
    assert r["risk"] == "danger"
    assert all(v["target_id"] in ("stove", "person") for v in r["detail"])


def test_o2_custom_labels_when_person_present_is_safe():
    """同一套自定义标签，人在画面时仍照常判 safe（不是一刀切报危险）。"""
    now = time.time()
    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=now - 120, updated_ts=now, last_risk="warn")
    r = patrol(lambda t: "stove", _label_agnostic_analyze, {},
               state=state, mode="away", targets=_CUSTOM_TARGETS)
    assert r["state"]["person_present"] is True and r["risk"] == "safe"


# ---------- O3 手机竖拍补拍：EXIF 方向 ----------

def _write_rotated_jpg(path: Path, w: int, h: int, orient: int):
    im = Image.new("RGB", (w, h), (180, 40, 40))
    im.paste(Image.new("RGB", (w // 2, h), (40, 40, 180)), (0, 0))
    ex = Image.Exif()
    ex[274] = orient                              # Orientation=6 需顺时针转 90°
    im.save(path, exif=ex)


def test_o3_vertical_phone_photo_exif_rotated_and_normalized(tmp_path):
    src = tmp_path / "phone_table.jpg"
    _write_rotated_jpg(src, 1200, 600, 6)         # 横向像素 + 旋转标签 = 竖拍
    out = prepare_frame(src, max_side=800, cache_dir=tmp_path / "cache")
    with Image.open(out) as o:
        assert o.size == (400, 800)               # 旧实现 (800,400) 横躺
        assert o.getexif().get(274, 1) in (None, 1)
    with Image.open(src) as orig:                 # 原文件不被改动
        assert orig.size == (1200, 600) and orig.getexif().get(274) == 6


def test_o3_small_rotated_photo_still_normalized(tmp_path):
    """长边没超红线但带方向标签：也不能原样返回（模型不会替你转 EXIF）。"""
    src = tmp_path / "small_phone.jpg"
    _write_rotated_jpg(src, 400, 200, 6)
    out = prepare_frame(src, max_side=800, cache_dir=tmp_path / "cache")
    assert out != str(src)
    with Image.open(out) as o:
        assert o.size == (200, 400)
        assert o.getexif().get(274, 1) in (None, 1)
    plain = tmp_path / "plain_small.jpg"
    Image.new("RGB", (400, 200), (1, 2, 3)).save(plain)
    assert prepare_frame(plain, max_side=800,
                         cache_dir=tmp_path / "cache") == str(plain)


# ---------- O4 断电重启续做：份量随快照恢复 ----------

_DISH4 = {"name": "四人份炖菜", "steps": ["焯水", "下锅", "收汁"], "mins": 30,
          "timers": [{"at": 2, "sec": 300}]}


def test_o4_restore_preserves_servings_and_legacy_snap():
    spoken = []
    s = CookSession(_DISH4, {"voice": spoken.append,
                             "screen": lambda m: None}, servings=4)
    s.start(now=1000.0)
    s.next()
    snap = s.to_dict()
    assert snap["servings"] == 4
    spoken2 = []
    r = CookSession.restore(snap, [_DISH4],
                            {"voice": spoken2.append, "screen": lambda m: None})
    assert r.servings == 4 and r.idx == 1
    r.start(now=2000.0)
    assert "4人份" in spoken2[-1]                    # 旧实现：2人份
    assert r.to_dict() == {"name": "四人份炖菜", "idx": 0,
                           "done": False, "servings": 4}

    # 兼容旧快照（无 servings 字段）与脏字段
    assert CookSession.restore({"name": "四人份炖菜", "idx": 1}, [_DISH4],
                               SINKS).servings == 2
    assert CookSession.restore({"name": "四人份炖菜", "servings": "坏了"},
                               [_DISH4], SINKS).servings == 2
    assert CookSession.restore({"name": "四人份炖菜", "servings": 0},
                               [_DISH4], SINKS).servings == 1


# ---------- O5 跨日晨报遇脏事件行 ----------

def test_o5_daily_summary_survives_dirty_events(tmp_path):
    """日志里混进 ts 为字符串/null、hazard 为数字的脏行：当日窗简报照常出。"""
    log = tmp_path / "dirty.jsonl"
    now = time.time()
    append_event(log, Event(ts=now - 10, source="patrol", position="kitchen",
                            scene="灶台", hazard="锅具干烧", confidence="高"))
    dirty = [
        {"ts": "昨天", "source": "p", "position": "k", "scene": "s",
         "hazard": "脏时间", "confidence": "高"},
        {"ts": None, "source": "p", "position": "k", "scene": "s",
         "hazard": "空时间", "confidence": "中"},
        {"ts": now - 5, "source": "p", "position": "k", "scene": "s",
         "hazard": 123, "confidence": None},
        [1, 2, 3],
    ]
    with open(log, "a", encoding="utf-8") as f:
        for row in dirty:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    win = daily_summary(str(log), since_ts=now - 60)
    assert win["total"] == 2                       # 好行 + 数字隐患行（ts 合法）
    assert win["top_hazards"] == ["123", "锅具干烧"] or \
        set(win["top_hazards"]) == {"123", "锅具干烧"}
    voice, screen = render_briefing(win, risk="warn")
    assert isinstance(voice, str) and "123" in voice and "锅具干烧" in voice
    assert "warn" in screen

    full = daily_summary(str(log))                 # 无窗口：脏 ts 行也不崩
    assert full["total"] == 4 and isinstance(full["top_hazards"], list)


# ---------- O6 OTA 后回放 ----------

def _write_raw_chain(path: Path, rows: list[dict]):
    """按 verify_chain 的规范口径串链写行（模拟新旧固件混合日志）。"""
    import hashlib
    prev = ""
    out = []
    for r in rows:
        body = {k: v for k, v in r.items() if k not in ("prev_hash", "hash")}
        h = hashlib.sha256(
            (prev + json.dumps(body, ensure_ascii=False, sort_keys=True)).encode()
        ).hexdigest()
        out.append(dict(body, prev_hash=prev, hash=h))
        prev = h
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                            for r in out), encoding="utf-8")


def test_o6_replay_tolerates_future_and_minimal_rows(tmp_path, capsys):
    log = tmp_path / "ota.jsonl"
    _write_raw_chain(log, [
        {"ts": 1.0, "source": "patrol", "position": "kitchen", "scene": "灶",
         "hazard": "新固件", "confidence": "高", "score": 0.9,
         "schema_version": 2},                     # OTA 后多字段
        {"ts": 2.0, "source": "voice", "position": "kitchen",
         "hazard": "缺字段老行", "score": 0.5},      # 缺 scene/confidence 等
        {"ts": 3.0, "source": "p", "position": "k", "scene": "s",
         "hazard": "低", "score": 0.1},
    ])
    rows = replay(log, verbose=True)               # 旧实现 Event(**e) TypeError
    assert [r["tier"] for r in rows] == ["high", "mid", "low"]
    assert rows[0]["hazard"] == "新固件" and rows[1]["hazard"] == "缺字段老行"
    assert "新固件" in capsys.readouterr().out


def test_o6_replay_dirty_score_verbose_and_non_dict_row(tmp_path, capsys):
    log = tmp_path / "dirty.jsonl"
    _write_raw_chain(log, [
        {"ts": 1.0, "source": "p", "position": "k", "scene": "s",
         "hazard": "脏分", "score": "bad"},
    ])
    with open(log, "a", encoding="utf-8") as f:
        f.write("[1, 2, 3]\n")                     # 非 dict 行：跳过不崩
    rows = replay(log, verbose=True)               # 旧实现 score:.2f 抛 ValueError
    assert len(rows) == 1 and rows[0]["tier"] == "low"
    assert "脏分" in capsys.readouterr().out
    assert len(read_events(log)) == 2              # 读侧保留原始 JSON 值
    assert replay(log, verbose=False)[0]["hazard"] == "脏分"