#!/usr/bin/env python3
"""手机补拍上传收件箱 + 设备主动请求补拍的端到端契约测试。

覆盖三件事：
1. 收件箱：验图 / 幂等去重 / 目录穿越 / 消费账；
2. merge_uploads：补拍图并入现有盘点、失败帧不伪造；
3. UI 统一食材池：空态两按钮、手机补图两段式（发请求→收补图入池）、确认门控与去重。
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


def test_readonly_status_history_and_photo_endpoints(tmp_path):
    """状态/历史/缩略图三个只读端点：数据真实、目录穿越被挡。"""
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    box = PhotoInbox(tmp_path / "inbox")
    box.receive(_png((5, 6, 7)), "fridge.png")
    box.collect()  # 消费一张 → 历史里应有 1 条
    box.request("台面仅识别到 1 样")  # 请求计数 +1
    srv = ThreadingHTTPServer(("127.0.0.1", 0), box.handler())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(path):
        return urllib.request.urlopen(base + path, timeout=5)

    try:
        st = json.loads(get("/status").read())
        assert st["ok"] and st["consumed"] == 1 and st["upload_requests"] == 1
        assert st["merged"] == 1
        hist = json.loads(get("/history").read())
        assert len(hist["rows"]) == 1 and hist["rows"][0]["photo"]
        # 缩略图能取到真实 JPEG/PNG 字节
        photo = get("/photo/" + hist["rows"][0]["photo"]).read()
        assert photo.startswith(b"\x89PNG") or photo.startswith(b"\xff\xd8")
        # 目录穿越：../ 被 _safe_name 收敛，取不到 inbox 外的文件
        try:
            get("/photo/../photo_events.jsonl").read()
            raised = False
        except urllib.error.HTTPError:
            raised = True
        assert raised  # 非图片/越界 → 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_token_auth_gates_all_endpoints_and_page_injects_it(tmp_path):
    """--token 口令：无口令 401，带口令可读；页面注入 token 供自身 JS 请求用。"""
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    box = PhotoInbox(tmp_path / "inbox", token="s3cret")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), box.handler())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def fetch(path, token=None):
        h = {"X-Token": token} if token else {}
        try:
            r = urllib.request.urlopen(
                urllib.request.Request(base + path, headers=h), timeout=5)
            return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        code, body = fetch("/status")
        assert code == 401 and json.loads(body)["reason"] == "unauthorized"
        code, body = fetch("/")
        assert code == 401  # 连上传页本身也要口令
        code, body = fetch("/", token="s3cret")
        assert code == 200 and b'var TOKEN="s3cret"' in body
        code, body = fetch("/status?token=s3cret")  # URL token 也认（缩略图用）
        assert code == 200 and json.loads(body)["ok"]
        code, _ = fetch("/status", token="wrong")
        assert code == 401
        # POST 也要口令
        try:
            urllib.request.urlopen(urllib.request.Request(
                base + "/upload?name=x.jpg", data=_png(),
                headers={"X-Token": "s3cret"}), timeout=5)
            ok = True
        except Exception:  # noqa: BLE001
            ok = False
        assert ok
    finally:
        srv.shutdown()
        srv.server_close()


def test_upload_failures_return_readable_chinese_and_no_broken_pipe(tmp_path):
    """坏图/空/超大包都返回可读中文，且超大包不会掐断手机连接。"""
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    box = PhotoInbox(tmp_path / "inbox", max_bytes=1024)  # 小上限，便于测超大
    srv = ThreadingHTTPServer(("127.0.0.1", 0), box.handler())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(data):
        try:
            r = urllib.request.urlopen(
                urllib.request.Request(base + "/upload?name=x.jpg", data=data),
                timeout=5)
            return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    try:
        code, bad = post(b"junk")  # 坏图
        assert code == 400 and bad["reason"] == "bad_image"
        assert "重拍" in bad["message"]  # 中文可读
        code, empty = post(b"")  # 空数据
        assert code == 400 and empty["reason"] == "empty" and "空" in empty["message"]
        code, big = post(b"x" * 2000)  # 超大包：必须收到 413 而不是 broken pipe
        assert code == 413 and big["reason"] == "too_large" and "太大" in big["message"]
    finally:
        srv.shutdown()
        srv.server_close()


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


# ---------------------------------------------------------------- UI 统一食材池（手机补图）
def _press(pt):
    return [(pt[0], pt[1], True), (pt[0], pt[1], False)]


def _loop_with_upload(tmp_path, ingest_ing):
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    box = PhotoInbox(tmp_path / "inbox")
    box.receive(_png(), "fridge.png")  # 手机已传到收件箱

    requests = []
    recommended = []

    def collect(current):
        return merge_uploads(box, current,
                             recognize=lambda p, **kw: {"ingredients": ingest_ing})

    def recommend(ing):
        recommended.append(list(ing))
        dishes = [{"name": "西红柿炒鸡蛋", "mins": 10, "needs": list(ing),
                   "missing": [x for x in ("西红柿",) if x not in ing],
                   "steps": ["炒"]}] if ing else []
        return {"dishes": dishes, "message": ""}

    ui.page = "recipe"
    # 空状态两个按钮：先点「手机补图」发请求，按钮变「收补图」，再点一次收货并入池
    r = ui.button_rects()
    upload_pt = (r["recipe_upload_btn"][0] + 2, r["recipe_upload_btn"][1] + 2)
    # 确认按钮与推荐页「开始教学」同坐标（底部最左）
    confirm_pt = (16 + 2, r["recipe_upload_btn"][1] + 2)
    exit_pt = (ui.button_rects()["exit"][0] + 2, ui.button_rects()["exit"][1] + 2)
    ui._touch.events = (_press(upload_pt) + _press(upload_pt)
                        + _press(confirm_pt) + _press(exit_pt) + _press(exit_pt))
    board_ui.run_ui_loop(
        ui, lambda t: str(frame), lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        recommend_fn=recommend,
        request_upload_fn=lambda reason, dishes: requests.append((reason, dishes)),
        collect_upload_fn=collect,
    )
    return ui, requests, recommended, tmp_path / "ui_events.jsonl"


def test_upload_tap_request_collect_merges_into_pool_then_confirm(tmp_path):
    ui, requests, recommended, log = _loop_with_upload(tmp_path, ingest_ing=["西红柿"])
    assert requests and "台面暂未识别到食材" in requests[0][0]
    assert ui.pool.sources_of("西红柿") == ["phone"]
    assert ui.ingredients == ["西红柿"]
    assert recommended == [["西红柿"]]  # 用户点确认后才推荐
    assert ui.dishes and ui.dishes[0]["name"] == "西红柿炒鸡蛋"
    assert not ui.upload_waiting
    ev = [json.loads(x)["event"] for x in log.read_text(encoding="utf-8").splitlines() if x]
    assert "upload_requested" in ev and "upload_merged" in ev and "pool_confirmed" in ev


def test_excluded_pool_item_not_sent_to_recommend(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["鸡蛋", "西红柿"], "camera")
    rects = ui.pool_chip_rects()
    cx, cy, cw, ch = rects["西红柿"]
    chip_pt = (cx + 4, cy + 4)
    confirm_pt = (ui.button_rects()["recipe_confirm"][0] + 2,
                  ui.button_rects()["recipe_confirm"][1] + 2)
    exit_pt = (ui.button_rects()["exit"][0] + 2, ui.button_rects()["exit"][1] + 2)
    got = []
    ui._touch.events = (_press(chip_pt) + _press(confirm_pt)
                        + _press(exit_pt) + _press(exit_pt))

    def recommend(ing):
        got.append(list(ing))
        return {"dishes": [{"name": "蛋汤", "steps": ["煮"], "needs": ing}], "message": ""}

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove"}], interval=999, rounds=0,
        sinks={"log_only": lambda m: None}, recommend_fn=recommend,
    )
    assert got == [["鸡蛋"]]
    assert ui.pool.sources_of("西红柿") == ["camera"]   # 来源保留，仅用户点掉
    assert ui.pool.is_excluded("西红柿")


def test_upload_unconfigured_is_honest_and_voice_still_works(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    upload_pt = (ui.button_rects()["recipe_upload_btn"][0] + 2,
                 ui.button_rects()["recipe_upload_btn"][1] + 2)
    voice_pt = (ui.button_rects()["recipe_voice_btn"][0] + 2,
                ui.button_rects()["recipe_voice_btn"][1] + 2)
    exit_pt = (ui.button_rects()["exit"][0] + 2, ui.button_rects()["exit"][1] + 2)
    ui._touch.events = (_press(upload_pt) + _press(voice_pt)
                        + _press(exit_pt) + _press(exit_pt))
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove"}], interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        log_path=str(tmp_path / "events.jsonl"),
        listen_fn=lambda on_tick=None: "还有鸡蛋",
    )
    assert not ui.upload_waiting
    assert ui.pool.sources_of("鸡蛋") == ["voice"]
    ev = [json.loads(x)["event"] for x in
          (tmp_path / "ui_events.jsonl").read_text(encoding="utf-8").splitlines() if x]
    assert "upload_unavailable" in ev and "voice_added" in ev
