"""第十轮·管线守门人测试（2026-12-18）：菜谱来源可信度的四个关口，dev mode。

此前所有用例都假设 recipes.json 已合规——本轮把**生产管线本身**钉住：
P1 标签白名单单一真源（fetch 与 validate 不各存一份）
P2 fetch_recipes.salvage：截断回切 / 围栏 / 多对象 / 垃圾输入
P3 fetch_recipes.pick_texts：信号分确定性选本、表头过滤、幂等
P4 validate_recipes.check：结构硬闸矩阵（步长/ mins/tags/needs/名称）
P5 fetch_recipes.structure：needs 零幻觉（本地关键词）、Dice 漂移拒收、池外拒收
P6 存量 recipes.json 对 check() 全绿 + coverage pass（数据回归闸）
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fr = _load("fetch_recipes")
vr = _load("validate_recipes")


# ---------- P1 标签单一真源 ----------

def test_p1_tag_whitelist_single_source():
    from kitchen.cooking import RECIPE_TAGS
    assert fr.TAGS_OK == RECIPE_TAGS                  # fetch 不再自存一份
    vns = vars(vr)
    assert not any(isinstance(v, (set, list)) and "家常" in str(v)
                   for k, v in vns.items()
                   if k.startswith("TAGS"))            # validate 也没有私有白名单


def test_p1_existing_tags_all_canonical():
    from kitchen.cooking import RECIPE_TAGS, load_recipes
    bad = [(r["name"], t) for r in load_recipes()
           for t in (r.get("tags") or []) if t not in RECIPE_TAGS]
    assert bad == []


# ---------- P2 salvage ----------

@pytest.mark.parametrize("raw,want", [
    ('{"name":"x","steps":["aa","bb"]}', {"name": "x"}),
    ('```json\n{"a":1}\n```', {"a": 1}),
    ('```\n{"a":2}', {"a": 2}),
    ('prefix {"a":3} middle', {"a": 3}),
    ('{"a":4,"b":{"c":5}} tail', {"a": 4}),
])
def test_p2_salvage_rescue(raw, want):
    got = fr.salvage(raw)
    assert got is not None and all(got.get(k) == v for k, v in want.items())


@pytest.mark.parametrize("raw", ["", "   ", "no braces", '{"a":', '{"a":1'])
def test_p2_salvage_unrescuable_none(raw):
    assert fr.salvage(raw) is None


# ---------- P3 pick_texts ----------

def test_p3_pick_texts_deterministic_and_filtered():
    rows = [["column", "column"],                     # 表头剔除
            ["菜A", ""],                               # 空文本剔除
            ["菜A", "切丁下锅加盐"],                    # 信号弱
            ["菜A", "鸡腿2个剁块焯3分钟"]]              # 信号强 → 选中
    a = fr.pick_texts(rows)
    b = fr.pick_texts(list(reversed(rows)))           # 顺序无关
    assert a == b == {"菜A": "鸡腿2个剁块焯3分钟"}


def test_p3_pick_texts_short_row_skipped():
    assert fr.pick_texts([["只有一列"]]) == {}


# ---------- P4 validate 结构硬闸 ----------

def _good():
    return {"name": "新菜", "needs": ["西红柿", "鸡蛋"],
            "steps": ["西红柿切块，鸡蛋打散", "下锅翻炒", "出锅装盘"],
            "mins": 10, "tags": ["家常"]}


@pytest.mark.parametrize("mut,why", [
    ({"name": "  "}, "bad_name"),
    ({"needs": ["榴莲"]}, "bad_needs:榴莲"),
    ({"needs": ["小葱"]}, "bad_needs:小葱"),           # pantry 也不许进 needs
    ({"steps": ["太短", "b"]}, "bad_steps"),
    ({"steps": ["合格", "", "合格"]}, "bad_steps"),
    ({"steps": ["合格", "合格"]}, "bad_steps"),         # 少于 3 步
    ({"steps": ["备好食材", "下锅翻炒", "出锅装盘"]}, "bad_steps_meta"),
    ({"steps": ["所有食材备好（西红柿、鸡蛋）", "下锅翻炒", "出锅装盘"]}, "bad_steps_meta"),
    ({"mins": 2}, "bad_mins"),
    ({"mins": "abc"}, "bad_mins"),
    ({"tags": ["神奇标签"]}, "bad_tags"),
    ({"tags": ["家常", "快", "下饭", "辣"]}, "bad_tags"),  # >3
])
def test_p4_check_matrix(mut, why):
    r = _good()
    r.update(mut)
    assert vr.check(r) == why, vr.check(r)


def test_p4_alias_normalized_before_check():
    r = _good()
    r["tags"] = ["家常菜"]
    assert vr.check(r) == ""                             # 别名先归一再判


# ---------- P5 structure：needs 零幻觉 ----------

def test_p5_needs_come_from_text_not_model(monkeypatch):
    calls = []

    def fake_ask(prompt, max_tokens, temperature):
        calls.append(prompt)
        return json.dumps({"name": "探针菜",
                           "steps": ["西红柿切块", "鸡蛋打散", "同炒出锅"],
                           "mins": 12, "tags": ["家常"]},
                          ensure_ascii=False)

    monkeypatch.setattr(fr, "ask", fake_ask)
    d = fr.structure("探针菜", "西红柿两个切块，鸡蛋三个打散，同炒两分钟出锅")
    assert d is not None
    assert set(d["needs"]) <= {"西红柿", "鸡蛋"}
    assert len(calls) == 1                               # 模型只做改写


def test_p5_pool_outside_rejected_without_model(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("池外菜不该调用模型")

    monkeypatch.setattr(fr, "ask", boom)
    assert fr.structure("芝士焗龙虾", "龙虾一只芝士两片焗十分钟") is None


def test_p5_step_drift_rejected(monkeypatch):
    monkeypatch.setattr(fr, "ask", lambda *a, **k: json.dumps(
        {"name": "x", "steps": ["完全不同的操作一", "完全不同的操作二",
                                "完全不同的操作三"], "mins": 5}))
    assert fr.structure("原菜", "西红柿切块下锅翻炒加盐出锅装盘") is None


def test_p5_single_char_shrimp_only_in_real_dishes(monkeypatch):
    monkeypatch.setattr(fr, "ask", lambda *a, **k: json.dumps(
        {"name": "x", "steps": ["虾处理干净", "下锅煮熟", "出锅装盘"],
         "mins": 8}))
    ok = fr.structure("白灼虾", "虾处理干净，下锅煮熟，出锅装盘装碟")
    assert ok is not None and "虾" in ok["needs"]      # 真实搭配仍认
    no = fr.structure("芝士焗龙虾", "龙虾一只芝士两片焗十分钟")
    assert no is None                                    # 龙虾≠虾，池外拒收


def test_p5_substring_dedup_keeps_long_name(monkeypatch):
    monkeypatch.setattr(fr, "ask", lambda *a, **k: json.dumps(
        {"name": "x", "steps": ["胡萝卜切丝", "下锅翻炒", "出锅装盘"],
         "mins": 8}))
    d = fr.structure("x", "胡萝卜切丝下锅翻炒出锅装盘")
    assert d is not None
    assert "胡萝卜" in d["needs"] and "萝卜" not in d["needs"]


# ---------- P6 存量数据回归闸 ----------

def test_p6_existing_recipes_pass_validate_and_coverage():
    from kitchen.cooking import coverage_stats, load_recipes
    recs = load_recipes()
    bad = [(r["name"], vr.check(r)) for r in recs if vr.check(r)]
    assert bad == [], bad
    st = coverage_stats(recs)
    assert st["pass"] is True, st
