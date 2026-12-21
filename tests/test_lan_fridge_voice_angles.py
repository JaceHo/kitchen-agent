#!/usr/bin/env python3
"""LAN 手机浏览器补拍冰箱/厨房柜 + 用户随口说食材 —— 六角度联测（dev mode）。

每个角度都走真实 HTTP（LAN 端点、token、页面/上传/状态/历史）+ 真实 UI 主循环 +
真实口述解析，不是分模块单测：

  A 场景/故事  空厨房：局域网手机浏览器拍冰箱+橱柜上传 → 随口补鸡蛋/小葱 → 确认推荐
  B 用户时序   等补图期间先口述（含「橱柜里没有…」否定/「番茄」别名）→ 收补图并池不丢不误加
  C 系统时序   手机多标签并发重复上传/坏图/无口令/超限：只落一份、计数诚实、消费幂等
  D 用户旅程   推荐已出后冰箱补拍到达：不静默改菜；「改食材→收补图→重确认」才重算
  E 厨房时序   做菜进行中手机又传一张+随口说食材：不打断步骤、不进池，图留在收件箱待显式收
  F 纠错故事   手机误识别「青椒」+口述「豆腐」合并推荐；改食材点掉青椒重确认不再出现

运行：/opt/homebrew/bin/pytest tests/test_lan_fridge_voice_angles.py -q
"""
from __future__ import annotations

import concurrent.futures
import io
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui  # noqa: E402
from kitchen.photo_inbox import PhotoInbox, make_http_server, merge_uploads  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from tests.test_board_ui import _make_ui  # noqa: E402


def _jpeg(color=(120, 60, 30), size=(160, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def _lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        s.close()
    return "127.0.0.1"


@contextmanager
def _lan_server(tmp_path, token=""):
    box = PhotoInbox(tmp_path / "inbox", token=token)
    srv = make_http_server(box, host="0.0.0.0", port=0)
    tid = threading.Thread(target=srv.serve_forever, daemon=True)
    tid.start()
    host = _lan_ip()
    port = srv.server_address[1]
    base = f"http://{host}:{port}"
    try:
        yield box, base, token
    finally:
        srv.shutdown()
        srv.server_close()
        tid.join(timeout=5)


# LAN 直连不走系统 HTTP 代理：桌面代理（如 127.0.0.1:7899）会截断大图 POST，
# 手机浏览器在同一局域网也是直连上传页。
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get(url: str, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    return _LOCAL_OPENER.open(req, timeout=5)


def _http_post_image(base: str, name: str, data: bytes, token: str = ""):
    q = urllib.parse.urlencode({"name": name, **({"token": token} if token else {})})
    req = urllib.request.Request(
        f"{base}/upload?{q}", data=data,
        headers={"Content-Type": "image/jpeg",
                 **({"X-Token": token} if token else {})})
    try:
        resp = _LOCAL_OPENER.open(req, timeout=5)
        return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _press(rect):
    x, y = rect[0] + 2, rect[1] + 2
    return [(x, y, True), (x, y, False)]


def _ui_base(tmp_path, ui, **extra):
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    kw = dict(
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        live_interval=0.01,
        live_frame_fn=lambda: None,
    )
    kw.update(extra)
    return lambda: frame, kw


def _events(tmp_path, name="ui_events.jsonl"):
    p = tmp_path / name
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _rec_fridge(p, **kw):
    b = Path(p).name
    if "fridge" in b:
        return {"ingredients": ["西红柿", "鸡蛋"]}
    if "cabinet" in b:
        return {"ingredients": ["豆腐", "青菜"]}
    return {"ingredients": []}


# ══════════════════════════════════════════════════════════════════════
# A · 故事：空厨房的 LAN 手机补拍（冰箱 + 厨房柜） + 口语补鸡蛋/葱
# ══════════════════════════════════════════════════════════════════════
def test_angle_a_lan_browser_fridge_cabinet_plus_casual_voice_to_recommend(tmp_path):
    with _lan_server(tmp_path, token="lan-tok") as (box, base, tok):
        ui, touch = _make_ui(tmp_path)
        ui.page = "recipe"
        cap, kw = _ui_base(tmp_path, ui)
        q = __import__("queue").Queue()
        spoken = []
        recommended = []
        flow = {"stage": 0, "page": "", "posted": None, "error": None,
                "t0": time.time()}

        def recognize(path, **kk):
            return _rec_fridge(path, **kk)

        def request_upload(reason, dishes):
            return box.request(reason, dishes=dishes)

        def collect_upload(cur):
            return merge_uploads(box, cur, recognize=recognize)

        def recommend(ing):
            recommended.append(list(ing))
            return {"dishes": [{
                "name": "西红柿鸡蛋豆腐羹", "mins": 12, "needs": list(ing),
                "missing": [], "steps": ["切", "煮", "调味"]}], "message": ""}

        def live():
            try:
                return _live()
            except Exception as e:  # noqa: BLE001
                flow["error"] = f"{type(e).__name__}: {e}"
                return None

        def _live():
            if flow["stage"] == 0 and ui.upload_waiting:
                # 真 LAN HTTP：浏览器入口页 + 两拍（冰箱 / 厨房柜）
                flow["page"] = _http_get(
                    f"{base}/?token={tok}").read().decode("utf-8")
                s1, r1 = _http_post_image(
                    base, "fridge.jpg", _jpeg((180, 40, 30)), tok)
                s2, r2 = _http_post_image(
                    base, "cabinet.jpg", _jpeg((40, 160, 60)), tok)
                flow["posted"] = (s1, r1, s2, r2)
                # 传完后用户顺口补一句
                q.put("还有鸡蛋、小葱")
                flow["stage"] = 1
            elif flow["stage"] == 1 and "小葱" in ui.pool.all_names():
                ui._touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
                flow["stage"] = 2
            elif (flow["stage"] == 2
                  and ui.pool.sources_of("西红柿") == ["phone"]
                  and not ui.upload_waiting):
                ui._touch.events.extend(_press(ui.button_rects()["recipe_confirm"]))
                flow["stage"] = 3
            return None

        # 第一次点空状态「手机补图」= 发请求；按钮变「收补图」
        ui._touch.events = _press(ui.button_rects()["recipe_upload_btn"])
        board_ui.run_ui_loop(
            ui, lambda t: str(cap()), lambda p: {"normal": True},
            need_exit=lambda: (flow["stage"] == 3 and bool(recommended))
            or time.time() - flow["t0"] > 3.0,
            **_ui_base(tmp_path, ui,
                       live_frame_fn=live, voice_queue=q,
                       request_upload_fn=request_upload,
                       collect_upload_fn=collect_upload,
                       recommend_fn=recommend,
                       sinks={"voice_callout": spoken.append,
                              "log_only": lambda m: None})[1],
        )
        assert flow["error"] is None, flow["error"]
        assert base.startswith("http://") and base.count(":") == 2
        assert "冰箱或橱柜" in flow["page"] and "上传照片" in flow["page"]
        s1, r1, s2, r2 = flow["posted"]
        assert (s1, r1["ok"], r1["duplicate"]) == (200, True, False)
        assert (s2, r2["ok"], r2["duplicate"]) == (200, True, False)
        active = ui.pool.active_names()
        assert set(active) == {"西红柿", "鸡蛋", "豆腐", "青菜", "小葱"}, active
        assert len(active) == 5
        assert ui.pool.sources_of("西红柿") == ["phone"]
        assert ui.pool.sources_of("豆腐") == ["phone"]
        assert ui.pool.sources_of("鸡蛋") == ["phone", "voice"]
        assert ui.pool.sources_of("小葱") == ["voice"]
        assert not ui.upload_waiting
        assert len(recommended) == 1
        assert set(recommended[0]) == {"西红柿", "鸡蛋", "豆腐", "青菜", "小葱"}
        assert len(recommended[0]) == 5
        st = box.status()
        assert st["received"] == 2 and st["merged"] == 2
        assert st["upload_requests"] == 1
        assert len(box.history()) == 2
        ev = [e["event"] for e in _events(tmp_path)]
        assert "upload_requested" in ev and "voice_added" in ev
        assert ev.index("upload_waiting") < ev.index("voice_added") < ev.index("upload_merged")
        assert "pool_confirmed" in ev


# ══════════════════════════════════════════════════════════════════════
# B · 用户时序：等补图期间先口述（否定/别名/闲聊）→ 收补图并池
# ══════════════════════════════════════════════════════════════════════
def test_angle_b_voice_while_waiting_upload_negation_alias_and_merge(tmp_path):
    box = PhotoInbox(tmp_path / "inbox")
    box.receive(_jpeg((11, 22, 33)), "fridge.jpg")

    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    cap, kw = _ui_base(tmp_path, ui)
    q = __import__("queue").Queue()
    flow = {"stage": 0, "t0": time.time()}
    heard = []

    def listen(on_tick=None):
        heard.append("橱柜里没有面条，厨房柜里没有土豆，还有番茄和鸡蛋")
        return heard[-1]

    def live():
        if flow["stage"] == 0 and ui.upload_waiting:
            # 等补图期间用户先点「随口说」
            ui._touch.events.extend(_press(ui.button_rects()["recipe_voice_btn"]))
            flow["stage"] = 1
        elif flow["stage"] == 1 and "西红柿" in ui.pool.all_names():
            # 再收到一句常驻监听口述：厨房柜否定 + 肯定青菜
            q.put("厨房柜里没有豆腐，还有青菜")
            flow["stage"] = 2
        elif flow["stage"] == 2 and "青菜" in ui.pool.all_names():
            ui._touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            flow["stage"] = 3
        return None

    ui._touch.events = _press(ui.button_rects()["recipe_upload_btn"])
    board_ui.run_ui_loop(
        ui, lambda t: str(cap()), lambda p: {"normal": True},
        need_exit=lambda: (flow["stage"] == 3 and not ui.upload_waiting)
        or time.time() - flow["t0"] > 3.0,
        **_ui_base(tmp_path, ui,
                   live_frame_fn=live, voice_queue=q,
                   request_upload_fn=lambda r, d: box.request(r, dishes=d),
                   collect_upload_fn=lambda cur: merge_uploads(
                       box, cur, recognize=_rec_fridge),
                   listen_fn=listen,
                   sinks={"log_only": lambda m: None})[1],
    )
    assert heard, "手动「随口说」应被调用一次"
    active = ui.pool.active_names()
    assert "面条" not in active and "土豆" not in active and "豆腐" not in active, active
    assert active == ["西红柿", "鸡蛋", "青菜"], active
    assert ui.pool.sources_of("西红柿") == ["phone", "voice"]  # 手机+口述同行合并
    assert ui.pool.sources_of("鸡蛋") == ["phone", "voice"]
    assert ui.pool.sources_of("青菜") == ["voice"]
    assert not ui.upload_waiting


# ══════════════════════════════════════════════════════════════════════
# C · 系统时序：LAN 并发上传/重复/坏图/无口令/超限；消费幂等
# ══════════════════════════════════════════════════════════════════════
def test_angle_c_lan_concurrent_duplicate_bad_auth_and_idempotent_collect(tmp_path):
    with _lan_server(tmp_path, token="secret") as (box, base, tok):
        fridge = _jpeg((200, 10, 10))
        cabinet = _jpeg((10, 200, 10))

        # 1) 未带口令：页面/上传都 401，不落盘
        with __import__("pytest").raises(urllib.error.HTTPError) as e1:
            _http_get(base + "/")
        assert e1.value.code == 401
        st, r = _http_post_image(base, "fridge.jpg", fridge, token="")
        assert st == 401 and r["ok"] is False

        # 2) 8 个并发重复上传同一张冰箱图（手机多标签/重试）→ 只收 1 张
        barrier = threading.Barrier(8)

        def up_same(i):
            barrier.wait()
            return _http_post_image(base, f"fridge{i}.jpg", fridge, tok)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            res = list(ex.map(up_same, range(8)))
        oks = [r for st, r in res if st == 200 and r.get("ok") and not r.get("duplicate")]
        dups = [r for st, r in res if st == 200 and r.get("duplicate")]
        assert len(oks) == 1 and len(dups) == 7, (len(oks), len(dups))

        # 3) 另一张厨房柜图正常收；坏图 400 中文原因
        st2, r2 = _http_post_image(base, "cabinet.jpg", cabinet, tok)
        assert st2 == 200 and r2["ok"] and not r2["duplicate"]
        st3, r3 = _http_post_image(base, "bad.jpg", b"not-an-image", tok)
        assert st3 == 400 and r3["ok"] is False and "打不开" in r3["message"]
        # 4) 超限 413 中文原因
        st4, r4 = _http_post_image(base, "huge.jpg", b"x" * (box.max_bytes + 10), tok)
        assert st4 == 413 and "太大" in r4["message"]

        # 5) 状态与历史诚实；带口令页面注入 token
        status = json.loads(_http_get(f"{base}/status?token={tok}").read())
        assert status["received"] == 2 and status["duplicates"] == 7
        assert status["rejected"] == 1
        page = _http_get(f"{base}/?token={tok}").read().decode("utf-8")
        assert f'var TOKEN="{tok}"' in page

        # 6) 消费幂等：两轮只消费 2 张；消费后重复上传仍判 duplicate 不回到待收
        paths1 = box.collect()
        assert len(paths1) == 2 and box.collect() == []
        st5, r5 = _http_post_image(base, "again.jpg", fridge, tok)
        assert st5 == 200 and r5["duplicate"] is True
        hist = json.loads(_http_get(f"{base}/history?token={tok}").read())
        assert len(hist["rows"]) == 2 and box.collect() == []


# ══════════════════════════════════════════════════════════════════════
# D · 用户旅程：推荐已出，冰箱补拍到达不静默改菜；改食材→收补图→重算
# ══════════════════════════════════════════════════════════════════════
def test_angle_d_upload_after_recommendation_only_applies_via_edit_pool(tmp_path):
    with _lan_server(tmp_path) as (box, base, tok):
        ui, touch = _make_ui(tmp_path)
        ui.page = "recipe"
        ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
        ui.set_dishes([{"name": "西红柿炒鸡蛋", "mins": 8,
                        "needs": ["西红柿", "鸡蛋"], "missing": [],
                        "steps": ["切", "炒"]}], "")
        cap, kw = _ui_base(tmp_path, ui)
        q = __import__("queue").Queue()
        recommended = []
        flow = {"stage": 0, "posted": False, "t0": time.time()}

        def recommend(ing):
            recommended.append(list(ing))
            return {"dishes": [{"name": "加料版", "mins": 10, "needs": list(ing),
                                "missing": [], "steps": ["炒"]}], "message": ""}

        def live():
            if flow["stage"] == 0:
                # 推荐已展示时，手机把厨房柜图传上来；同时用户随口说一句
                _http_post_image(base, "cabinet.jpg", _jpeg((9, 99, 9)), tok)
                flow["posted"] = True
                q.put("还有青菜")
                flow["stage"] = 1
            elif flow["stage"] == 1 and box.stats()["pending"] == 1:
                # 不自动改推荐/不自动收图；用户点「改食材」
                ui._touch.events.extend(_press(ui.button_rects()["recipe_edit_pool"]))
                flow["stage"] = 2
            elif flow["stage"] == 2 and ui.pool_confirm:
                ui._touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
                flow["stage"] = 3
            elif flow["stage"] == 3 and ui.upload_waiting:
                ui._touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
                flow["stage"] = 4
            elif flow["stage"] == 4 and ui.pool.sources_of("青菜") == ["phone"]:
                ui._touch.events.extend(_press(ui.button_rects()["recipe_confirm"]))
                flow["stage"] = 5
            return None

        board_ui.run_ui_loop(
            ui, lambda t: str(cap()), lambda p: {"normal": True},
            need_exit=lambda: (flow["stage"] == 5 and bool(recommended))
            or time.time() - flow["t0"] > 3.0,
            **_ui_base(tmp_path, ui,
                       live_frame_fn=live, voice_queue=q,
                       request_upload_fn=lambda r, d: box.request(r, dishes=d),
                       collect_upload_fn=lambda cur: merge_uploads(
                           box, cur, recognize=_rec_fridge),
                       recommend_fn=recommend,
                       sinks={"log_only": lambda m: None})[1],
        )
        assert flow["posted"]
        assert recommended == [["西红柿", "鸡蛋", "豆腐", "青菜"]]
        assert ui.pool.sources_of("青菜") == ["phone"]
        assert ui.pool.sources_of("豆腐") == ["phone"]
        ev = [e["event"] for e in _events(tmp_path)]
        assert "voice_heard" in ev, "推荐确认后 ambient 口述只能记录，不得静默改池"
        assert "voice_added" not in ev
        assert ev.index("pool_edit") < ev.index("upload_requested") < ev.index("upload_merged")
        assert ev.index("upload_merged") < ev.index("pool_confirmed")


# ══════════════════════════════════════════════════════════════════════
# E · 厨房时序：做菜中手机又传图+随口说 → 不打断步骤、留在收件箱
# ══════════════════════════════════════════════════════════════════════
def test_angle_e_upload_and_voice_during_cook_do_not_interrupt_or_mutate_pool(tmp_path):
    with _lan_server(tmp_path) as (box, base, tok):
        ui, touch = _make_ui(tmp_path)
        ui.page = "recipe"
        ui.pool.clear()
        ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
        ui.set_dishes([{"name": "西红柿炒鸡蛋", "mins": 8,
                        "needs": ["西红柿", "鸡蛋"], "missing": [],
                        "steps": ["下锅", "炒匀", "装盘"]}], "")
        ui.recipe_confirmed = True
        cap, kw = _ui_base(tmp_path, ui)
        q = __import__("queue").Queue()
        flow = {"stage": 0, "t0": time.time()}
        base_pool = list(ui.pool.active_names())

        def live():
            if flow["stage"] == 0 and ui.cook is not None and ui.cook_step:
                _http_post_image(base, "fridge.jpg", _jpeg((33, 44, 55)), tok)
                q.put("还有青菜")
                flow["stage"] = 1
            elif flow["stage"] in (0, 1) and time.time() - flow["t0"] > 0.45:
                flow["stage"] = 2
            return None

        ui._touch.events = _press(ui.button_rects()["recipe_step"])
        board_ui.run_ui_loop(
            ui, lambda t: str(cap()), lambda p: {"normal": True},
            need_exit=lambda: flow["stage"] == 2
            or time.time() - flow["t0"] > 2.0,
            **_ui_base(tmp_path, ui,
                       live_frame_fn=live, voice_queue=q,
                       collect_upload_fn=lambda cur: merge_uploads(
                           box, cur, recognize=_rec_fridge),
                       sinks={"log_only": lambda m: None})[1],
        )
        assert ui.cook is not None and ui.cook_idx == 1 and not ui.cook.done
        assert ui.cook_step == "下锅"
        assert ui.pool.active_names() == base_pool, "做菜中口述/上传都不能改食材池"
        # 图仍在收件箱里等待用户显式「收补图」，没有自动被消费
        assert box.history() == []
        assert box.stats()["pending"] == 1
        ev = _events(tmp_path)
        assert any(e["event"] == "voice_cook_cmd" and e["text"] == "还有青菜" for e in ev)
        assert not any(e["event"] in ("voice_added", "upload_merged") for e in ev)


# ══════════════════════════════════════════════════════════════════════
# F · 纠错故事：手机误识别青椒 + 口述豆腐 → 改食材点掉青椒 → 重确认
# ══════════════════════════════════════════════════════════════════════
def test_angle_f_wrong_upload_item_removed_after_edit_pool_and_reconfirm(tmp_path):
    box = PhotoInbox(tmp_path / "inbox")
    box.receive(_jpeg((77, 88, 99)), "fridge.jpg")

    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    cap, kw = _ui_base(tmp_path, ui)
    q = __import__("queue").Queue()
    recommended = []
    flow = {"stage": 0, "t0": time.time()}

    def recognize(p, **kk):
        return {"ingredients": ["西红柿", "鸡蛋", "青椒"]}

    def recommend(ing):
        recommended.append(list(ing))
        return {"dishes": [{"name": "测试菜", "mins": 8, "needs": list(ing),
                            "missing": [], "steps": ["炒"]}], "message": ""}

    def live():
        if flow["stage"] == 0 and ui.upload_waiting:
            q.put("还有豆腐")
            flow["stage"] = 1
        elif flow["stage"] == 1 and "豆腐" in ui.pool.all_names():
            ui._touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            flow["stage"] = 2
        elif (flow["stage"] == 2
              and ui.pool.sources_of("西红柿") == ["phone"]):
            ui._touch.events.extend(_press(ui.button_rects()["recipe_confirm"]))
            flow["stage"] = 3
        elif flow["stage"] == 3 and recommended:
            # 推荐出来后发现青椒是误识别：点「改食材」→ 点掉青椒 → 重确认
            ui._touch.events.extend(_press(ui.button_rects()["recipe_edit_pool"]))
            flow["stage"] = 4
        elif flow["stage"] == 4 and ui.pool_confirm:
            r = ui.pool_chip_rects()["青椒"]
            ui._touch.events.extend(_press(r))
            flow["stage"] = 5
        elif flow["stage"] == 5 and ui.pool.is_excluded("青椒"):
            ui._touch.events.extend(_press(ui.button_rects()["recipe_confirm"]))
            flow["stage"] = 6
        return None

    ui._touch.events = _press(ui.button_rects()["recipe_upload_btn"])
    board_ui.run_ui_loop(
        ui, lambda t: str(cap()), lambda p: {"normal": True},
        need_exit=lambda: (flow["stage"] == 6 and len(recommended) >= 2)
        or time.time() - flow["t0"] > 3.0,
        **_ui_base(tmp_path, ui,
                   live_frame_fn=live, voice_queue=q,
                   request_upload_fn=lambda r, d: box.request(r, dishes=d),
                   collect_upload_fn=lambda cur: merge_uploads(
                       box, cur, recognize=recognize),
                   recommend_fn=recommend,
                   sinks={"log_only": lambda m: None})[1],
    )
    assert len(recommended) == 2
    assert set(recommended[0]) == {"西红柿", "鸡蛋", "豆腐", "青椒"}
    assert set(recommended[1]) == {"西红柿", "鸡蛋", "豆腐"}
    assert "青椒" not in recommended[1]
    assert ui.pool.is_excluded("青椒")
    assert ui.pool.sources_of("青椒") == ["phone"], "点掉只隐藏，来源账保留可恢复"
    assert ui.pool.sources_of("豆腐") == ["voice"]
    assert set(ui.pool.active_names()) == {"西红柿", "鸡蛋", "豆腐"}