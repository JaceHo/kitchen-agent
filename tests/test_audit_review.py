#!/usr/bin/env python3
"""巡检/烹饪复盘审计（事件历史 + 照片证据 + 报告）测试。

覆盖：
- 数据层：审计哈希链、照片内容寻址归档、篡改/缺失检测；
- 边端 UI：640×480 记录页布局（主图 368×276 + 右侧时间线 + 底部翻页/筛选）、
  Tab 条件显示、行点击/翻页/筛选、空态、链断提示、无照片诚实占位；
- 主循环：菜谱全链路（口述入池 → 去/恢复食材 → 确认 → 推荐 → 开始做 →
  下一步 → 完成 → 换一道）与巡检轮次都落审计、带归档照片；
- 报告：Markdown / 单文件自包含 HTML（内嵌照片）、完整性校验与 CLI 退出码。

运行：PYTHONPATH=/tmp/ka-deps39 /usr/bin/python3 -m pytest tests/test_audit_review.py -q
"""
from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen import board_ui  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from scripts import audit_report  # noqa: E402
from tests.test_board_ui import _make_ui  # noqa: E402


def _jpeg(path: Path, color=(180, 40, 30), size=(160, 120)) -> Path:
    Image.new("RGB", size, color).save(path, format="JPEG")
    return path


def _press(rect):
    x, y = rect[0] + 2, rect[1] + 2
    return [(x, y, True), (x, y, False)]


# ══════════════════════════════════════════════════════════════════════
# 1 · 数据层：链 / 照片归档 / 篡改与缺失检测
# ══════════════════════════════════════════════════════════════════════
def test_audit_log_chain_archives_photos_and_detects_tamper(tmp_path):
    src = _jpeg(tmp_path / "src.jpg")
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    r1 = log.record("patrol", "round", title="巡检 · 警告",
                    summary="灶台有明火离人", photo=src,
                    meta={"risk": "warn", "detail": [{"target": "灶台", "normal": False}]})
    r2 = log.record("pool", "confirm", title="确认食材池 · 2 样",
                    summary="西红柿、鸡蛋", photo=src,
                    meta={"ingredients": ["西红柿", "鸡蛋"]})
    # 同一张照片按内容哈希只归档一份；第二条照片仍指向该文件
    r3 = log.record("cook", "start", title="开始做 · 西红柿炒鸡蛋",
                    summary="切西红柿", photo=src, meta={"dish": "西红柿炒鸡蛋"})
    assert r1["photo"] and r1["photo"].startswith("audit_photos/")
    assert r1["photo"] == r2["photo"] == r3["photo"]
    assert r1["photo_sha256"] == r2["photo_sha256"] == r3["photo_sha256"]
    assert len(list((tmp_path / "audit_photos").iterdir())) == 1
    assert audit_mod.verify_audit_chain(tmp_path / "audit.jsonl") == {
        "ok": True, "count": 3, "broken_at": None, "reason": ""}
    vp = audit_mod.verify_photos(tmp_path / "audit.jsonl")
    assert vp["ok"] and vp["total"] == 3 and vp["ok_count"] == 3
    assert audit_mod.summarize(log.entries())["counts"] == {
        "patrol": 1, "pool": 1, "select": 0, "cook": 1, "diet": 0}
    assert [e["kind"] for e in log.entries(newest_first=True)] == ["cook", "pool", "patrol"]
    assert len(log.entries(kind="recipe")) == 2

    # 篡改照片 → 哈希不一致（链本身仍 OK，照片证据失败）
    photo_path = tmp_path / r1["photo"]
    photo_path.write_bytes(b"tampered")
    vp2 = audit_mod.verify_photos(tmp_path / "audit.jsonl")
    assert not vp2["ok"] and vp2["mismatch"] == 3 and vp2["missing"] == 0

    # 篡改某条事件正文 → 链在该行断裂
    p = tmp_path / "audit.jsonl"
    lines = p.read_text(encoding="utf-8").splitlines()
    bad = json.loads(lines[1])
    bad["title"] = "被改过的标题"
    lines[1] = json.dumps(bad, ensure_ascii=False)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    chk = audit_mod.verify_audit_chain(p)
    assert not chk["ok"] and chk["broken_at"] == 2

    # 删除照片 → missing 统计
    photo_path.unlink()
    vp3 = audit_mod.verify_photos(p)
    assert vp3["missing"] == 3 and vp3["mismatch"] == 0

    # 照片源不存在：诚实留空，不伪造路径/哈希
    r4 = log.record("select", "recommend", title="推荐 1 道菜", summary="",
                    photo=tmp_path / "nope.jpg", meta={})
    assert r4["photo"] == "" and r4["photo_sha256"] == ""


# ══════════════════════════════════════════════════════════════════════
# 2 · UI：记录页布局、三 Tab、行点击/翻页/筛选、证据主图
# ══════════════════════════════════════════════════════════════════════
def _seed_audit(tmp_path):
    p1 = _jpeg(tmp_path / "patrol.jpg", (200, 30, 30))
    p2 = _jpeg(tmp_path / "cook.jpg", (30, 160, 90))
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    log.record("patrol", "round", title="巡检 · 危险", summary="灶台明火无人",
               photo=p1, meta={"risk": "danger", "ts": 1})
    log.record("pool", "add", title="相机识别 · 2 样", summary="西红柿、鸡蛋",
               photo=p2, meta={"source": "camera"})
    log.record("select", "recommend", title="推荐 2 道菜", summary="西红柿炒鸡蛋、番茄蛋汤",
               photo=p2, meta={"dishes": ["西红柿炒鸡蛋", "番茄蛋汤"]})
    log.record("cook", "start", title="开始做 · 西红柿炒鸡蛋", summary="切西红柿",
               photo=p2, meta={"dish": "西红柿炒鸡蛋", "idx": 1, "total": 2})
    return log.path


def test_audit_page_layout_tabs_and_interactions(tmp_path):
    audit_path = _seed_audit(tmp_path)
    ui, _fake = _make_ui(tmp_path)
    # 未绑定审计前：旧两 Tab 行为不变（兼容独立 UI 测试）
    assert "tab_audit" not in ui.button_rects()
    ui.set_audit_store(audit_path)
    # 顶栏三 Tab 各 54×44，互不重叠且在屏内
    ui.page = "audit"
    rects = ui.button_rects()
    assert {"tab_patrol", "tab_recipe", "tab_audit", "exit",
            "audit_prev", "audit_filter", "audit_next"} <= set(rects)
    assert "voice_btn" not in rects and "omni_btn" not in rects
    tabs = [rects["tab_patrol"], rects["tab_recipe"], rects["tab_audit"]]
    for x, y, w, h in tabs:
        assert w >= 44 and h >= 44 and x >= 0 and x + w <= 640 and y + h <= 480
    assert tabs[0][0] + tabs[0][2] <= tabs[1][0]
    assert tabs[1][0] + tabs[1][2] <= tabs[2][0]
    assert tabs[2][0] + tabs[2][2] <= rects["exit"][0]
    # 底栏三按钮均 ≥44 高、宽 >= 150
    for key in ("audit_prev", "audit_filter", "audit_next"):
        x, y, w, h = rects[key]
        assert w >= 150 and h == 74 and y + h <= 480

    ui.render()
    c = ui._disp.last
    texts = [t[2] for t in c.texts]
    assert "复盘回看" in texts and "记录" in texts and "巡检" in texts and "烹饪" in texts
    # 默认选中最新一条（做菜 · 开始做），左侧主图 368×276 显示归档照片
    sel = ui.audit_selected()
    assert sel["title"] == "开始做 · 西红柿炒鸡蛋"
    assert any(t.startswith("全部 · 1/4") for t in texts), texts[:8]
    assert any("链 OK·4" in t for t in texts)
    assert c.images and c.images[0][0] == 16 and c.images[0][1] == 58
    assert c.images[0][2].resized == (368, 276)
    # 右侧 4 行时间线，每行 ≥44px 热区，点击第 2 行（较新的推荐条）可选中
    rows = ui.audit_row_rects()
    assert set(rows) == {"0", "1", "2", "3"}
    for rx, ry, rw, rh in rows.values():
        assert rh >= 44 and rw >= 100
        assert 390 <= rx < 640
    hit = ui.hit((rows["1"][0] + 5, rows["1"][1] + 5))
    assert hit == "audit_row:1"
    picked = ui.audit_select(1)
    assert picked["title"] == "推荐 2 道菜"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("全部 · 2/4" in t for t in texts)
    # 翻到更早：+1；顶部/底部边界钳制
    ui.audit_step(1)
    assert ui.audit_selected()["title"] == "相机识别 · 2 样"
    ui.audit_step(99)
    assert ui.audit_selected()["title"] == "巡检 · 危险"
    assert ui.audit_idx == 3
    ui.audit_step(-99)
    assert ui.audit_idx == 0
    # 筛选循环：全部 → 巡检（1 条）→ 菜谱（3 条）→ 全部
    assert ui.audit_cycle_filter() == "patrol"
    assert [e["kind"] for e in ui.audit_filtered()] == ["patrol"]
    assert ui.audit_idx == 0 and ui.audit_selected()["title"] == "巡检 · 危险"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("巡检 · 1/1" in t for t in texts)
    assert any("巡检 · 危险" in t for t in texts)
    assert ui.audit_cycle_filter() == "recipe"
    assert len(ui.audit_filtered()) == 3
    # 新增「饮食」筛选：有独立过滤但样本里没有饮食记录；再循环回全部
    assert ui.audit_cycle_filter() == "diet"
    assert ui.audit_filtered() == []
    ui.render()  # 空筛选不崩
    assert ui.audit_cycle_filter() == "all"
    assert len(ui.audit_filtered()) == 4
    # 筛选后只显示筛选内按钮，无语音/问AI按钮
    ui.audit_filter = "patrol"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "筛选：巡检" in texts
    assert "语音" not in texts
    # 正在复盘页看旧条目时，新事件到来保持选中，不把用户跳走
    ui.audit_filter = "all"
    ui.audit_idx = 2
    pinned = ui.audit_selected()["hash"]
    audit_mod.AuditLog(tmp_path / "audit.jsonl").record(
        "patrol", "ack", title="我在这里", summary="用户确认在场", photo=None, meta={})
    ui.reload_audit()
    assert ui.audit_selected()["hash"] == pinned
    assert ui.audit_idx == 3


def test_audit_empty_state_no_photo_and_broken_chain_notice(tmp_path):
    ui, _fake = _make_ui(tmp_path)
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    ui.set_audit_store(log.path)
    ui.page = "audit"
    ui.render()
    c = ui._disp.last
    texts = [t[2] for t in c.texts]
    assert "还没有复盘记录" in texts
    assert "链 OK·0" in texts
    assert "已最新" in texts and "已最早" in texts
    assert ui.audit_row_rects() == {}
    assert ui.hit((100, 200)) is None

    # 只有一条无照片事件：主图显示诚实占位，不伪造图片
    log.record("patrol", "round", title="巡检 · 安全", summary="一切正常",
               photo=None, meta={"risk": "safe"})
    ui.reload_audit()
    ui.render()
    c = ui._disp.last
    texts = [t[2] for t in c.texts]
    assert "该事件没有照片证据" in texts
    assert not c.images  # 没有任何证据图绘制
    assert any("巡检 · 安全" in t for t in texts)

    # 破坏链：UI 显示「链断@」且不崩
    p = tmp_path / "audit.jsonl"
    lines = p.read_text(encoding="utf-8").splitlines()
    bad = json.loads(lines[0])
    bad["summary"] = "被改了"
    p.write_text(json.dumps(bad, ensure_ascii=False) + "\n", encoding="utf-8")
    ui.reload_audit()
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any(t.startswith("链断@1") for t in texts), texts[:10]


# ══════════════════════════════════════════════════════════════════════
# 3 · 主循环：菜谱全链路 + 巡检轮次落审计并带照片
# ══════════════════════════════════════════════════════════════════════
def test_recipe_loop_audit_full_journey_with_photos(tmp_path):
    frame1 = _jpeg(tmp_path / "frame1.jpg", (190, 60, 40))
    frame2 = _jpeg(tmp_path / "frame2.jpg", (40, 160, 90))
    ui, _touch = _make_ui(tmp_path)
    ui.page = "recipe"
    q: queue.Queue = queue.Queue()
    flow = {"stage": 0, "t0": time.time()}

    dishes = [
        {"name": "西红柿炒鸡蛋", "mins": 8, "needs": ["西红柿", "鸡蛋", "小葱"],
         "steps": ["切西红柿", "炒鸡蛋"]},
        {"name": "番茄蛋汤", "mins": 6, "needs": ["西红柿", "鸡蛋"],
         "steps": ["切番茄", "煮汤"]},
    ]

    def live():
        # 用不同帧内容区分阶段，验证归档照片是独立副本
        chosen = str(frame2 if flow["stage"] >= 2 else frame1)
        if flow["stage"] == 0 and ui.live_frame:
            q.put("还有西红柿、鸡蛋、小葱")
            flow["stage"] = 1
        elif (flow["stage"] == 1 and "小葱" in ui.pool.all_names()
              and ui.pool_confirm and not ui._touch.events):
            rect = ui.pool_chip_rects()["小葱"]
            ui._touch.events.extend(_press(rect))
            flow["stage"] = 11
        elif (flow["stage"] == 11 and "小葱" not in ui.pool.active_names()
              and not ui._touch.events):
            rect = ui.pool_chip_rects()["小葱"]
            ui._touch.events.extend(_press(rect))
            flow["stage"] = 12
        elif (flow["stage"] == 12 and "小葱" in ui.pool.active_names()
              and ui.pool_confirm and not ui._touch.events):
            ui._touch.events.extend(_press(ui.button_rects()["recipe_confirm"]))
            flow["stage"] = 2
        elif flow["stage"] == 2 and ui.dishes and not ui._touch.events:
            ui._touch.events.extend(_press(ui.button_rects()["recipe_step"]))
            flow["stage"] = 3
        elif (flow["stage"] == 3 and ui.cook and ui.cook.idx == 1
              and not ui.cook.done and not ui._touch.events):
            ui._touch.events.extend(_press(ui.button_rects()["recipe_step"]))
            flow["stage"] = 4
        elif (flow["stage"] == 4 and ui.cook and ui.cook.idx == 2
              and not ui.cook.done and not ui._touch.events):
            ui._touch.events.extend(_press(ui.button_rects()["recipe_step"]))
            flow["stage"] = 5
        elif (flow["stage"] == 5 and ui.cook and ui.cook.done
              and not ui._touch.events):
            ui._touch.events.extend(_press(ui.button_rects()["recipe_next_dish"]))
            flow["stage"] = 6
        return chosen

    board_ui.run_ui_loop(
        ui, lambda t: str(frame1), lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        live_interval=0.01, live_frame_fn=live,
        voice_queue=q,
        recommend_fn=lambda names: {"dishes": dishes, "message": ""},
        need_exit=lambda: (flow["stage"] == 6 and ui.dish_idx == 1)
        or time.time() - flow["t0"] > 8.0,
    )

    audit_path = tmp_path / "audit.jsonl"
    assert audit_path.exists(), "主循环应自动创建 audit.jsonl"
    entries = audit_mod.read_audit(audit_path)
    chain = audit_mod.verify_audit_chain(audit_path)
    assert chain["ok"] and chain["count"] == len(entries)
    photos = audit_mod.verify_photos(audit_path)
    assert photos["ok"] and photos["total"] >= 1

    pairs = [(e["kind"], e["action"]) for e in entries]
    assert ("pool", "add") in pairs
    assert ("pool", "toggle") in pairs
    assert ("pool", "confirm") in pairs
    assert ("select", "recommend") in pairs
    assert ("cook", "start") in pairs
    assert ("cook", "step") in pairs
    assert ("cook", "done") in pairs
    assert ("select", "switch_dish") in pairs
    # 每条菜谱事件都带归档照片且内容校验通过
    assert all(e["photo"].startswith("audit_photos/") for e in entries)
    for e in entries:
        assert e["photo_sha256"]
        assert audit_mod.entry_photo_path(e, audit_path).is_file()
    # 至少归档了两张不同帧（阶段切换后换了台面帧）
    archived = {e["photo"] for e in entries}
    assert len(archived) >= 2, archived
    # 关键事件内容可复盘：开始做/完成/换菜都带菜名与步骤摘要
    by_action = {}
    for e in entries:
        by_action.setdefault((e["kind"], e["action"]), []).append(e)
    start = by_action[("cook", "start")][0]
    assert "西红柿炒鸡蛋" in start["title"]
    assert start["summary"] and start["meta"]["via"] == "button"
    done = by_action[("cook", "done")][0]
    assert "做好了" in done["title"] and done["meta"]["done"] is True
    switch = by_action[("select", "switch_dish")][0]
    assert "番茄蛋汤" in switch["title"]
    toggle = by_action[("pool", "toggle")][0]
    assert toggle["meta"]["name"] == "小葱"
    confirm = by_action[("pool", "confirm")][0]
    assert set(confirm["meta"]["ingredients"]) == {"西红柿", "鸡蛋", "小葱"}
    add_ev = by_action[("pool", "add")][0]
    assert add_ev["meta"]["source"] in ("ambient", "voice")
    assert "小葱" in add_ev["meta"]["ingredients"]
    # 回到记录页默认落在最新一条（换菜事件），不是旧选中项
    assert ui.page != "audit"
    assert ui.audit_selected()["hash"] == entries[-1]["hash"]


def test_patrol_round_audit_and_ui_review_flow(tmp_path):
    frame = _jpeg(tmp_path / "patrol_cap.jpg", (220, 50, 40))
    ui, _touch = _make_ui(tmp_path)
    t0 = time.time()
    flow = {"reviewed": False}

    def live():
        if not flow["reviewed"] and ui.audit_entries and ui.page == "patrol":
            # 巡检完成后点顶栏「记录」查看刚生成的审计条目
            rect = ui.button_rects()["tab_audit"]
            ui._touch.events.extend(_press(rect))
            flow["reviewed"] = True
        return None

    analyze_calls = {"n": 0}

    def analyze(p):
        analyze_calls["n"] += 1
        return {"normal": False, "summary": "灶台有明火无人", "hazards": ["明火无人"]}

    report = board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        live_interval=0.01, live_frame_fn=live,
        need_exit=lambda: (flow["reviewed"]
                           and ui.page == "audit"
                           and ui.audit_selected() is not None)
        or time.time() - t0 > 5.0,
    )
    assert analyze_calls["n"] == 1
    audit_path = tmp_path / "audit.jsonl"
    entries = audit_mod.read_audit(audit_path)
    assert len(entries) == 1
    ev = entries[0]
    assert ev["kind"] == "patrol" and ev["action"] == "round"
    assert "巡检" in ev["title"]
    assert ev["photo"].startswith("audit_photos/")
    assert audit_mod.verify_photos(audit_path)["ok"]
    assert ev["meta"]["detail"] and ev["meta"]["detail"][0]["target"] == "灶台"
    assert ev["meta"]["detail"][0]["normal"] is False
    assert ev["meta"]["risk"] in ("safe", "warn", "danger", "unknown")
    assert isinstance(report, dict)
    # 巡检完成后已通过「记录」Tab 进入复盘页，选中的就是该巡检事件
    assert ui.page == "audit"
    sel = ui.audit_selected()
    assert sel is not None and sel["hash"] == ev["hash"]
    assert ui.audit_chain["ok"] and ui.audit_chain["count"] == 1
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "复盘回看" in texts and "记录" in texts
    assert any("巡检" in t for t in texts)


# ══════════════════════════════════════════════════════════════════════
# 4 · 报告：Markdown / 单文件 HTML（内嵌照片）/ 完整性与 CLI
# ══════════════════════════════════════════════════════════════════════
def test_audit_report_markdown_html_and_cli_exit_codes(tmp_path):
    audit_path = _seed_audit(tmp_path)
    md_path = tmp_path / "report.md"
    meta_md = audit_report.generate_report(audit_path, md_path)
    assert meta_md["ok"] and meta_md["format"] == "md"
    md = md_path.read_text(encoding="utf-8")
    assert "# 厨房复盘审计报告" in md
    assert "哈希链：✅ OK（4 条）" in md
    assert "巡检 1" in md and "做菜 1" in md
    assert "开始做 · 西红柿炒鸡蛋" in md
    assert "推荐 2 道菜" in md
    assert "audit_photos/" in md

    html_path = tmp_path / "report.html"
    meta_html = audit_report.generate_report(audit_path, html_path)
    assert meta_html["ok"] and meta_html["format"] == "html"
    doc = html_path.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in doc and "厨房复盘审计报告" in doc
    assert "哈希链 OK · 4 条" in doc
    assert "data:image/jpeg;base64," in doc  # 单文件自包含嵌入证据照片
    assert "开始做 · 西红柿炒鸡蛋" in doc and "巡检 · 危险" in doc
    assert "食材池" in doc and "选菜" in doc and "做菜" in doc
    assert audit_report.main(["--audit", str(audit_path), "--out", str(tmp_path / "cli.html")]) == 0
    assert (tmp_path / "cli.html").exists()

    # 损坏一条记录：报告顶部告警且 CLI 非零
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    bad = json.loads(lines[0])
    bad["summary"] = "被篡改"
    lines[0] = json.dumps(bad, ensure_ascii=False)
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    meta_bad = audit_report.generate_report(audit_path, tmp_path / "bad.md")
    assert not meta_bad["ok"]
    bad_md = (tmp_path / "bad.md").read_text(encoding="utf-8")
    assert "哈希链：❌ 断裂于第 1 条" in bad_md
    assert audit_report.main(["--audit", str(audit_path), "--out", str(tmp_path / "bad.html")]) == 1
    bad_html = (tmp_path / "bad.html").read_text(encoding="utf-8")
    assert "哈希链断裂 @第 1 条" in bad_html

    # 空日志也可生成（不崩，提示还没有记录）
    empty = tmp_path / "empty_audit.jsonl"
    empty.write_text("", encoding="utf-8")
    meta_empty = audit_report.generate_report(empty, tmp_path / "empty.md")
    assert meta_empty["ok"]
    assert "还没有复盘记录" in (tmp_path / "empty.md").read_text(encoding="utf-8")

def test_verify_photos_persists_hash_cache_across_restart(tmp_path, monkeypatch):
    from kitchen import audit_log as al
    img = tmp_path / "p.jpg"
    img.write_bytes(b"jpeg-bytes-persist")
    declared = al._sha_bytes(img.read_bytes())
    audit = tmp_path / "audit.jsonl"
    entry = {"ts": 1.0, "kind": "patrol", "photo": "p.jpg",
             "photo_sha256": declared}
    audit.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    al._PHOTO_HASH_CACHE.clear()
    al._PHOTO_CACHE_LOADED_DIRS.discard(str(tmp_path.resolve()))
    first = al.verify_photos(audit, [entry])
    assert first["ok"] and (tmp_path / ".photo_hash_cache.json").exists()
    # 模拟管理台重启：内存缓存清空后应从磁盘恢复，不重新读取/哈希照片
    al._PHOTO_HASH_CACHE.clear()
    al._PHOTO_CACHE_LOADED_DIRS.discard(str(tmp_path.resolve()))
    def boom(_data):
        raise AssertionError("should reuse persisted photo hash cache")
    monkeypatch.setattr(al, "_sha_bytes", boom)
    second = al.verify_photos(audit, [entry])
    assert second["ok"] and second["ok_count"] == 1
