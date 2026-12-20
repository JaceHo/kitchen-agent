#!/usr/bin/env python3
"""手机补拍上传收件箱 + 设备主动请求补拍的端到端契约测试。

覆盖三件事：
1. 收件箱：验图 / 幂等去重 / 目录穿越 / 消费账；
2. merge_uploads：补拍图并入现有盘点、失败帧不伪造；
3. UI 主动询问态：弱盘点触发请求、跳过、重新收图合并重算（含埋点）。
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui  # noqa: E402
from kitchen.photo_inbox import PhotoInbox, merge_uploads  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from tests.test_board_ui import _make_ui  # noqa: E402


def _png(color=(120, 60, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- 收件箱
def test_receive_validates_duplicate_and_traversal(tmp_path):
    box = PhotoInbox(tmp_path)
    img = _png()
    r1 = box.receive(img, "fridge.png")
    assert r1["ok"] and not r1["duplicate"]
    assert box.receive(img, "fridge.png")["duplicate"]  # 同图换名也幂等
    assert box.receive(_png((1, 2, 3)), "renamed.png")["duplicate"] is False
    bad = box.receive(b"junk", "bad.jpg")
    assert not bad["ok"] and bad["reason"] == "bad_image"
    trav = box.receive(_png((9, 9, 9)), "../../etc/passwd")
    assert trav["ok"] and "passwd" in Path(trav["path"]).name
    assert ".." not in Path(trav["path"]).name


def test_request_writes_structured_event(tmp_path):
    box = PhotoInbox(tmp_path)
    req = box.request("台面仅识别到 1 样", dishes=["西红柿炒鸡蛋"])
    assert req["kind"] == "upload_request" and req["target"] == "fridge_or_counter"
    rec = json.loads((tmp_path / "photo_events.jsonl").read_text(
        encoding="utf-8").splitlines()[0])
    assert rec["id"] == req["id"] and rec["reason"] == "台面仅识别到 1 样"


def test_phone_upload_page_serves_and_accepts_image(tmp_path):
    """手机浏览器 GET / 拿到上传页，POST 图片能被收件箱接收（端到端 HTTP）。"""
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    box = PhotoInbox(tmp_path / "inbox")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), box.handler())
    tid = threading.Thread(target=srv.serve_forever, daemon=True)
    tid.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
        assert 'type="file"' in page and "capture=" in page  # 手机拍照入口
        assert "/upload?name=" in page and "arrayBuffer" in page  # raw POST 端点
        img = _png((7, 8, 9))
        req = urllib.request.Request(base + "/upload?name=fridge.jpg", data=img,
                                     headers={"Content-Type": "image/jpeg"})
        res = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
        assert res["ok"] and not res["duplicate"]
        assert box.stats()["pending"] == 1
        health = json.loads(urllib.request.urlopen(base + "/health", timeout=5).read())
        assert health["ok"] and health["pending"] == 1
    finally:
        srv.shutdown()
        srv.server_close()
        tid.join(timeout=5)


def test_collect_is_idempotent_and_ledgered(tmp_path):
    box = PhotoInbox(tmp_path)
    box.receive(_png(), "fridge.png")
    box.receive(_png((3, 3, 3)), "counter.jpg")
    paths = box.collect()
    assert len(paths) == 2 and all(Path(p).exists() for p in paths)
    assert box.collect() == []  # 二次收不到
    assert box.stats()["consumed"] == 2


def test_merge_uploads_adds_ingredients_without_fabrication(tmp_path):
    box = PhotoInbox(tmp_path)
    box.receive(_png(), "fridge.png")
    merged = merge_uploads(box, ["鸡蛋"],
                           recognize=lambda p, **kw: {"ingredients": ["西红柿"]})
    assert "鸡蛋" in merged["ingredients"] and "西红柿" in merged["ingredients"]
    assert merged["added"] == 1 and merged["sources"] == 1
    # 空收件箱：原样返回，不凭空加料
    empty = merge_uploads(PhotoInbox(tmp_path / "empty"), ["鸡蛋"])
    assert empty["ingredients"] == ["鸡蛋"] and empty["added"] == 0


# ---------------------------------------------------------------- UI 主动询问
def _press(pt):
    return [(pt[0], pt[1], True), (pt[0], pt[1], False)]


def _loop_with_upload(tmp_path, ingest_ing):
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    box = PhotoInbox(tmp_path / "inbox")
    box.receive(_png(), "fridge.png")  # 提前放一张补拍图

    requests = []

    def capture(target):
        return str(frame)

    def recognize(path):
        return {"ingredients": ["鸡蛋"]}  # 弱盘点：仅 1 样

    def recommend(ing):
        dishes = [{"name": "西红柿炒鸡蛋", "mins": 10, "needs": ing,
                   "missing": [x for x in ("西红柿",) if x not in ing],
                   "steps": ["炒"]}] if ing else []
        return {"dishes": dishes, "message": ""}

    # 测试注入的 collect：用真实 merge_uploads；识别器对补拍图吐 ingest_ing
    def collect(current):
        return merge_uploads(box, current,
                             recognize=lambda p, **kw: {"ingredients": ingest_ing})

    ui.page = "recipe"
    scan_rect = ui.button_rects()["recipe_scan"]
    scan_pt = (scan_rect[0] + 2, scan_rect[1] + 2)
    # 询问态的「重新收图」热区 = (16, y, 340, 74)，与底栏同 y；扫描后按钮切换
    retry_pt = (16 + 2, scan_rect[1] + 2)
    exit_pt = (ui.button_rects()["exit"][0] + 2, ui.button_rects()["exit"][1] + 2)
    ui._touch.events = ([] + _press(scan_pt) + _press(retry_pt) + _press(exit_pt)
                        + _press(exit_pt))
    board_ui.run_ui_loop(
        ui, capture, lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        recognize_fn=recognize, recommend_fn=recommend,
        request_upload_fn=lambda reason, dishes: requests.append((reason, dishes)),
        collect_upload_fn=collect,
    )
    return ui, requests, tmp_path / "ui_events.jsonl"


def test_weak_scan_asks_then_retry_merges_and_recomputes(tmp_path):
    ui, requests, log = _loop_with_upload(tmp_path, ingest_ing=["西红柿"])
    assert requests and "1 样食材" in requests[0][0]
    assert not ui.ask_upload  # 收图后退出询问态
    assert set(ui.ingredients) == {"鸡蛋", "西红柿"}
    ev = [json.loads(x)["event"] for x in log.read_text(encoding="utf-8").splitlines() if x]
    assert "upload_requested" in ev and "upload_merged" in ev


def test_upload_skip_keeps_current_recommendation(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["鸡蛋"], [{"name": "蛋汤", "steps": ["煮"]}])
    ui.set_ask_upload("补拍更准")
    rects = ui.button_rects()
    assert set(rects) >= {"recipe_upload_retry", "recipe_upload_skip"}
    assert rects["recipe_upload_retry"][3] >= 74  # 热区红线
    assert rects["recipe_upload_skip"][3] >= 74
    skip_pt = (rects["recipe_upload_skip"][0] + 2, rects["recipe_upload_skip"][1] + 2)
    exit_pt = (rects["exit"][0] + 2, rects["exit"][1] + 2)
    ui._touch.events = ([] + _press(skip_pt) + _press(exit_pt) + _press(exit_pt))
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove"}], interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
    )
    assert not ui.ask_upload and ui.dishes[0]["name"] == "蛋汤"


def test_no_request_fn_degrades_to_old_flow(tmp_path):
    """未注入请求回调时，弱盘点不进入询问态（既有行为零改动）。"""
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    frame = tmp_path / "c.jpg"
    frame.write_bytes(b"j")
    scan_pt = (ui.button_rects()["recipe_scan"][0] + 2,
               ui.button_rects()["recipe_scan"][1] + 2)
    exit_pt = (ui.button_rects()["exit"][0] + 2, ui.button_rects()["exit"][1] + 2)
    ui._touch.events = ([] + _press(scan_pt) + _press(exit_pt) + _press(exit_pt))
    board_ui.run_ui_loop(
        ui, lambda t: str(frame), lambda p: {"normal": True},
        targets=[{"id": "stove"}], interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        recognize_fn=lambda p: {"ingredients": ["鸡蛋"]},
        recommend_fn=lambda ing: {"dishes": [], "message": "没找到"},
    )
    assert not ui.ask_upload
