"""第七轮刁钻测试：用户旅程 / 用户时序 / 厨房与系统时序 / 口述数据 / 并发补拍 / 巡检输出。

6 个角度，每个角度既是行为契约也是数据回归闸：
  NG1 选菜阶段的否定句不能被 _choose 当肯定菜名反选
  NG2 ASR 噪声/空串不能冲掉可执行指令的防抖锚点
  NG3 合成时钟会话必须穿透 status/tick/handle/switch；epoch 0 是合法状态锚点
  NG4 口述食材的主语、地点前缀与转折分句否定作用域
  NG5 手机补拍同内容多文件不重复送模型；同毫秒请求 id 不撞车
  NG6 VLM 判定后的无关 JSON 不能把真判定顶掉
"""
import io
import math
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen.cooking import CookSession  # noqa: E402
from kitchen.ingredient_pool import parse_spoken_ingredients  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.photo_inbox import PhotoInbox  # noqa: E402
from kitchen.state import KitchenState, risk_level, update_state  # noqa: E402
from kitchen.vision import parse_verdict  # noqa: E402
from kitchen.voice_flow import VoiceFlow  # noqa: E402


# ---------------------------------------------------------------------------
# NG1 用户旅程：选菜阶段说「不要 X」不能反被选中 X
# ---------------------------------------------------------------------------

def _choice_flow():
    said = []
    flow = VoiceFlow(
        sinks={"voice": said.append, "screen": lambda *_: None},
        available=["土豆"],
    )
    flow.handle("今天吃什么")
    assert len(flow.dishes) >= 2
    assert flow.phase == "choosing" and flow.cook is None
    return flow, said


@pytest.mark.parametrize("template", [
    "不要{name}", "别做{name}", "我不吃{name}", "不想吃{name}", "不选{name}",
])
def test_ng1_negating_named_dish_does_not_start_cooking(template):
    flow, said = _choice_flow()
    name = flow.dishes[0]["name"]
    before = len(said)
    r = flow.handle(template.format(name=name))
    assert r["phase"] == "choosing"
    assert flow.cook is None, "用户明确拒绝的菜不能创建 CookSession"
    assert "不做" in r["voice"] and name in r["voice"]
    assert len(said) == before + 1


@pytest.mark.parametrize("phrase", ["不要第一个", "别做第一个", "取消第一个", "我不吃第一个"])
def test_ng1_negating_first_candidate_keeps_choosing_then_allows_real_choice(phrase):
    flow, _ = _choice_flow()
    first = flow.dishes[0]["name"]
    r = flow.handle(phrase)
    assert r["phase"] == "choosing"
    assert flow.cook is None
    assert "不做" in r["voice"] and first in r["voice"]
    r2 = flow.handle("第一个", now=1000.0)
    assert r2["phase"] == "cooking" and flow.cook is not None
    assert r2["dish"] == first


def test_ng1_rejecting_second_dish_does_not_block_choosing_first():
    flow, _ = _choice_flow()
    first, second = flow.dishes[0]["name"], flow.dishes[1]["name"]
    r = flow.handle("不要" + second)
    assert r["phase"] == "choosing" and flow.cook is None
    assert second in r["voice"]
    r2 = flow.handle("第一个", now=1000.0)
    assert r2["dish"] == first and flow.cook is not None


def test_ng1_positive_name_choice_and_change_still_work():
    flow, _ = _choice_flow()
    target = flow.dishes[1]["name"]
    flow.handle("换一道")
    assert flow.phase == "choosing" and flow.cook is None
    r = flow.handle("就做" + target, now=1000.0)
    assert r["phase"] == "cooking" and r["dish"] == target
    assert flow.cook is not None


# ---------------------------------------------------------------------------
# NG2 用户时序：ASR 噪声/空识别不能重置防抖锚点
# ---------------------------------------------------------------------------

def _debounce_session():
    dish = {"name": "防抖菜", "needs": [], "mins": 5,
            "steps": ["一", "二", "三"], "timers": []}
    s = CookSession(dish, {})
    s.start(now=1000.0)
    return s


def test_ng2_unknown_noise_does_not_reset_debounce():
    s = _debounce_session()
    r1 = s.handle("下一步", now=1000.0)
    assert not r1.get("deduped") and s.idx == 1
    n = s.handle("嗯啊", now=1000.2)
    assert "没听懂" in n["voice"] and "deduped" not in n
    r2 = s.handle("下一步", now=1000.4)
    assert r2.get("deduped") is True, "0.4s 内 ASR 复读不能连跳两步"
    assert s.idx == 1


def test_ng2_empty_asr_does_not_reset_debounce():
    s = _debounce_session()
    s.handle("下一步", now=1000.0)
    e = s.handle("   ", now=1000.1)
    assert "没听懂" in e["voice"] and "deduped" not in e
    r = s.handle("下一步", now=1000.3)
    assert r.get("deduped") is True and s.idx == 1


def test_ng2_next_after_debounce_window_still_advances():
    s = _debounce_session()
    s.handle("下一步", now=1000.0)
    s.handle("嗯啊", now=1000.2)
    r = s.handle("下一步", now=1002.0)
    assert not r.get("deduped") and s.idx == 2


def test_ng2_repeated_unknown_still_answered_not_deduped():
    s = _debounce_session()
    r1 = s.handle("嗯啊", now=1000.0)
    r2 = s.handle("嗯啊", now=1000.2)
    assert "没听懂" in r1["voice"] and "没听懂" in r2["voice"]
    assert "deduped" not in r1 and "deduped" not in r2


def test_ng2_negated_refresh_still_allows_following_next():
    s = _debounce_session()
    s.handle("下一步", now=1000.0)
    neg = s.handle("先别继续", now=1000.2)
    assert "先不往下走" in neg["voice"]
    r = s.handle("下一步", now=1000.4)
    assert not r.get("deduped") and s.idx == 2


def test_ng2_noise_does_not_overwrite_previous_exec_anchor():
    s = _debounce_session()
    s.handle("下一步", now=1000.0)
    s.handle("嗯啊", now=1000.4)
    r = s.handle("下一步", now=1000.8)
    assert r.get("deduped") is True and s.idx == 1


# ---------------------------------------------------------------------------
# NG3 系统/厨房时序：合成时钟穿透 + epoch 0 状态锚点
# ---------------------------------------------------------------------------

def _timer_session(steps=("一",), timers=None):
    if timers is None:
        timers = [{"at": 1, "sec": 30}]
    s = CookSession({"name": "计时菜", "needs": [], "mins": 5,
                     "steps": list(steps), "timers": timers}, {})
    s.start(now=1000.0)
    return s


def test_ng3_synthetic_status_without_now_does_not_use_wall_clock():
    s = _timer_session()
    s.next(now=1000.0)
    assert "过点" not in s.status()["voice"]
    assert "过点" not in s.status(now="bad")["voice"]
    assert "做到第1步" in s.status(now="bad")["voice"]
    assert "过点" in s.status(now=1031.0)["voice"]


def test_ng3_synthetic_tick_without_now_or_dirty_now_never_misfires():
    s = _timer_session()
    s.next(now=1000.0)
    assert s.tick() == []
    assert s.tick(now="bad") == []
    assert s.tick(now=1029.0) == []
    fired = s.tick(now=1030.0)
    assert fired and "计时到了" in fired[0]["voice"]


def test_ng3_synthetic_handle_without_now_keeps_session_timer_anchor():
    s = _timer_session(steps=("一", "二"), timers=[{"at": 1, "sec": 30}])
    s.handle("下一步")               # 没有 now：仿真会话沿用 1000，不是墙钟
    assert s.idx == 1 and s._armed_at.get(1) == 0.0
    assert s.tick(now=1029.0) == []
    assert s.tick(now=1030.0), "按墙钟写入 armed_at 时这里永远到不了点"


def test_ng3_synthetic_switch_without_now_rearms_from_session_clock():
    s = _timer_session(steps=("一", "二"),
                       timers=[{"at": 1, "sec": 30}, {"at": 2, "sec": 10}])
    s.next(now=1000.0)
    assert s.tick(now=1030.0)
    r = s.switch(1)                  # 没传 now：必须用 1000 重挂，不是墙钟
    assert r["step"] == "一" and s._armed_at[1] == 0.0
    assert s.tick(now=1029.0) == []
    assert s.tick(now=1030.0), "重挂计时不能被墙钟偏移推到未来"


def test_ng3_state_epoch_zero_is_valid_anchor_not_uninitialized():
    st = update_state(KitchenState(), 0.9, False, ts=0.0, mode="home")
    assert st.updated_ts == 0.0 and st.stove_hot == 0.9
    assert st.evolved(0.0).stove_hot == pytest.approx(0.9)
    assert st.evolved(3600.0).stove_hot == 0.0
    assert risk_level(st, ts=3600.0) == "safe"


def test_ng3_state_default_none_and_dirty_first_frame_stays_finite():
    fresh = KitchenState()
    assert fresh.updated_ts is None
    assert fresh.evolved(1000.0).stove_hot == 0.0
    st = update_state(KitchenState(), 0.9, False, ts="not-a-clock", mode="home")
    assert st.updated_ts is not None and math.isfinite(st.updated_ts)
    assert st.updated_ts > 0


# ---------------------------------------------------------------------------
# NG4 口述食材：主语/地点前缀 + 转折分句否定
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("我没有西红柿", []),
    ("我家没有鸡蛋", []),
    ("我们家里没有土豆", []),
    ("冰箱里没有土豆", []),
    ("厨房里没有鸡蛋", []),
    ("我冰箱里没有土豆", []),
    ("不想吃西红柿", []),
    ("我不吃鸡蛋和西红柿", []),
])
def test_ng4_subject_or_place_prefixed_negation_is_honored(text, expected):
    assert parse_spoken_ingredients(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("我没有西红柿但是有鸡蛋", ["鸡蛋"]),
    ("没有西红柿但是有鸡蛋", ["鸡蛋"]),
    ("没有西红柿，不过有鸡蛋", ["鸡蛋"]),
    ("没有西红柿可是有鸡蛋", ["鸡蛋"]),
    ("没有鸡蛋只有西红柿", ["西红柿"]),
    ("我没有西红柿但是也没有鸡蛋", []),
    ("没有西红柿，有鸡蛋", ["鸡蛋"]),
    ("我没有西红柿，但是有鸡蛋和土豆", ["鸡蛋", "土豆"]),
])
def test_ng4_transition_clause_scopes_negation_per_clause(text, expected):
    assert parse_spoken_ingredients(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("我有西红柿", ["西红柿"]),
    ("我家有西红柿和鸡蛋", ["西红柿", "鸡蛋"]),
    ("冰箱里有鸡蛋", ["鸡蛋"]),
    ("我有西红柿，没有鸡蛋", ["西红柿"]),
    ("没有西红柿，还有鸡蛋", ["鸡蛋"]),
])
def test_ng4_positive_clauses_survive_subject_stripping(text, expected):
    assert parse_spoken_ingredients(text) == expected


# ---------------------------------------------------------------------------
# NG5 手机补拍：同图多文件去重 + 请求 id 并发唯一
# ---------------------------------------------------------------------------

def _png(color):
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(buf, format="PNG")
    return buf.getvalue()


def test_ng5_same_content_two_files_collected_once(tmp_path):
    box = PhotoInbox(str(tmp_path))
    data = _png((50, 60, 70))
    (box.inbox_dir / "manual_a.png").write_bytes(data)
    (box.inbox_dir / "manual_b.png").write_bytes(data)
    paths = box.collect(prepare=False)
    assert len(paths) == 1
    assert box.status()["consumed"] == 1
    assert len(box.history()) == 1
    assert box.collect(prepare=False) == []
    assert box.status()["consumed"] == 1
    assert len(box.history()) == 1


def test_ng5_distinct_images_are_not_over_deduped(tmp_path):
    box = PhotoInbox(str(tmp_path))
    (box.inbox_dir / "a.png").write_bytes(_png((10, 20, 30)))
    (box.inbox_dir / "b.png").write_bytes(_png((200, 100, 50)))
    paths = box.collect(prepare=False)
    assert len(paths) == 2 and box.status()["consumed"] == 2


def test_ng5_same_hash_arriving_later_is_skipped_by_ledger(tmp_path):
    box = PhotoInbox(str(tmp_path))
    data = _png((50, 60, 70))
    (box.inbox_dir / "first.png").write_bytes(data)
    assert len(box.collect(prepare=False)) == 1
    (box.inbox_dir / "retry.png").write_bytes(data)
    assert box.collect(prepare=False) == []
    assert box.status()["consumed"] == 1


def test_ng5_request_ids_unique_same_millisecond(tmp_path, monkeypatch):
    box = PhotoInbox(str(tmp_path))
    monkeypatch.setattr(time, "time", lambda: 1234.567)
    r1 = box.request("a")
    r2 = box.request("b")
    assert r1["id"] != r2["id"]
    assert r1["id"].startswith("req_1234567_")
    assert r2["id"].startswith("req_1234567_")
    assert r1["kind"] == r2["kind"] == "upload_request"


def test_ng5_request_id_sequence_handles_burst_without_collision(tmp_path, monkeypatch):
    box = PhotoInbox(str(tmp_path))
    monkeypatch.setattr(time, "time", lambda: 1700000000.123)
    ids = [box.request(f"shot{i}")["id"] for i in range(12)]
    assert len(set(ids)) == 12


# ---------------------------------------------------------------------------
# NG6 VLM 输出：尾部无关 JSON 不吞真判定
# ---------------------------------------------------------------------------

_VERDICT = ('{"scene":"灶台","person_present":false,'
            '"appliances":[{"name":"燃气灶","state":"running","confidence":"高"}],'
            '"hazards":[{"item":"锅具干烧","confidence":"高","evidence":"冒烟"}],'
            '"normal":false,"summary":"锅具干烧"}')


def test_ng6_trailing_unrelated_json_keeps_verdict():
    v = parse_verdict(_VERDICT + ' 备注 {"foo":1}')
    assert v["scene"] == "灶台" and v["summary"] == "锅具干烧"
    assert v["normal"] is False
    assert v["hazards"] and v["hazards"][0]["item"] == "锅具干烧"
    assert v["appliances"] and v["appliances"][0]["name"] == "燃气灶"


def test_ng6_patrol_keeps_hazard_detail_with_trailing_json():
    raw = _VERDICT + ' 备注 {"foo":1}'
    rep = patrol(lambda t: "f.jpg", lambda f: parse_verdict(raw), {},
                 targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == ["灶台"]
    assert "锅具干烧" in rep["summary"]
    assert "判定存疑" not in rep["summary"]


def test_ng6_schema_then_answer_then_note_picks_answer():
    raw = ('{"type":"object","properties":{"scene":{"type":"string"},'
           '"hazards":{"type":"array"}}} 答案：' + _VERDICT + ' 备注 {"foo":1}')
    v = parse_verdict(raw)
    assert v["scene"] == "灶台" and v["summary"] == "锅具干烧"
    assert v["hazards"] and v["hazards"][0]["item"] == "锅具干烧"


def test_ng6_trailing_plain_note_still_parses_verdict():
    v = parse_verdict(_VERDICT + " 备注：光线偏暗，请人工复核。")
    assert v["scene"] == "灶台" and v["summary"] == "锅具干烧"
    assert v["hazards"] and v["hazards"][0]["item"] == "锅具干烧"


def test_ng6_trailing_comma_repair_regression():
    raw = ('{"scene":"灶台","hazards":[{"item":"锅具干烧","confidence":"高"}],'
           '"normal":false,"summary":"锅具干烧",}')
    v = parse_verdict(raw)
    assert v["summary"] == "锅具干烧"
    assert v["hazards"] and v["hazards"][0]["item"] == "锅具干烧"


def test_ng6_non_verdict_object_only_has_defined_behavior():
    v = parse_verdict('{"foo":1}')
    assert isinstance(v, dict)
    assert v["hazards"] == [] and v["appliances"] == []
    assert v["normal"] is False and v["scene"] == ""