#!/usr/bin/env python3
"""菜谱语音闭环 · 六角度全面联测（dev mode / 本机全链路，不是孤立单测）。

用户真实链路：LAN 手机/浏览器补拍冰箱+厨房柜 → 用户随口补/删食材 → 点击或
语音选菜自动继续 → 做菜步骤与流程逻辑双向语音 → 厨房闲聊/纠错/计时/审计。

  A 场景/故事  真 ego-browser 打开 LAN 上传页传冰箱+橱柜 → 随口补鸡蛋/小葱 →
               语音「今天吃什么」自动确认推荐 → 语音「第一个」自动开做第1步 → 下一步
  B 用户旅程   点击路径（确认→换一道→开始教学）与语音路径（确认看推荐→换一道→报菜名/
               「开始」）等价；推荐/确认门不被闲聊绕过；拒绝「不要第一个」不误开做
  C 用户时序   做菜中连续语音：下一步（ASR 复读去重）/先别继续/重复/还要多久/换到第N步；
               状态回答含当前步、下一步与计时剩余，不跳步不丢状态
  D 厨房时序   带计时步骤到点提醒（带菜名，只响一次）→ 流程问答（然后呢）→ 换回该步
               重挂计时再次到点 → 换步做完；计时/完成与审计一致
  E Casual     闲聊不误改池/不误选；否定+肯定混合口述（「橱柜里没有西红柿，还有鸡蛋和土豆」）；
               「不要第一个」拒绝；改食材后口述「没有鸡蛋」去掉；语音巡检/菜谱切页不丢状态
  F 系统时序   并发 LAN 上传（重复图幂等）+ 并发重复「今天吃什么」只确认推荐一次 +
               做菜语音推进 + TTS pause/speak/resume 顺序 + 审计哈希链/照片证据全通过

运行：/opt/homebrew/bin/pytest tests/test_recipe_voice_casual_angles.py -q
"""
from __future__ import annotations

import concurrent.futures
import io
import json
import os
import queue
import shutil
import socket
import subprocess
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

from kitchen import audit_log, board_ui  # noqa: E402
from kitchen.photo_inbox import PhotoInbox, make_http_server, merge_uploads  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from tests.test_board_ui import _make_ui  # noqa: E402

DISH_TOMATO = {
    "name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
    "missing": [], "steps": ["西红柿切块", "鸡蛋打散炒熟盛出", "合炒调味出锅"],
}
DISH_POTATO = {
    "name": "酸辣土豆丝", "mins": 10, "needs": ["土豆"], "missing": [],
    "steps": ["土豆切丝泡水", "热油爆香", "大火快炒出锅"],
}
DISH_PEPPER = {
    "name": "青椒肉丝", "mins": 12, "needs": ["青椒", "猪肉"], "missing": [],
    "steps": ["切肉丝", "腌制入味", "下锅滑炒", "出锅装盘"],
    "timers": [{"at": 2, "sec": 30, "say": "该下锅滑炒了"}],
}


# ---------------------------------------------------------------- helpers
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
    host, port = _lan_ip(), srv.server_address[1]
    try:
        yield box, f"http://{host}:{port}", token
    finally:
        srv.shutdown()
        srv.server_close()
        tid.join(timeout=5)


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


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


def _events(tmp_path):
    p = tmp_path / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _base(tmp_path, **extra):
    kw = dict(
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        live_interval=0.01, live_frame_fn=lambda: None,
    )
    kw.update(extra)
    return kw


def _rec_fridge_cabinet(path, **kw):
    b = Path(path).name
    if "fridge" in b:
        return {"ingredients": ["西红柿", "鸡蛋"]}
    if "cabinet" in b:
        return {"ingredients": ["豆腐", "青菜"]}
    return {"ingredients": []}


def _ego_upload_two(base_url: str, token: str, files: list[str], timeout: int = 45):
    """用本机 ego-browser 真打开 LAN 上传页并连续上传两张照片。"""
    exe = shutil.which("ego-browser") or str(Path.home() / ".local" / "bin" / "ego-browser")
    if not Path(exe).exists():
        return None, "ego-browser 不可用"
    space = f"kitchen-lan-{os.getpid()}-{int(time.time() * 1000)}"
    url = f"{base_url}/?token={urllib.parse.quote(token)}" if token else f"{base_url}/"
    js = f"""
const NAME = {json.dumps(space)};
const URL = {json.dumps(url)};
const F1 = {json.dumps(files[0])};
const F2 = {json.dumps(files[1])};
const out = {{}};
const task = await createTaskSpace(NAME);
const page = task.page("p1");
await page.goto(URL);
out.title = await page.title();
out.heading = await page.evaluate(() => document.querySelector("h1")?.textContent || "");
await page.setInputFiles("#f", [F1]);
await page.evaluate(() => {{ show("待上传第一张", ""); }});
await page.click("#b");
await page.waitForFunction(() => {{ const b = document.getElementById("b"); const m = document.getElementById("msg"); return b && !b.disabled && m && /上传成功/.test(m.textContent); }}, undefined, {{ timeout: 15000 }});
out.first = await page.evaluate(() => document.getElementById("msg").textContent);
await page.evaluate(() => {{ show("待上传第二张", ""); }});
await page.setInputFiles("#f", [F2]);
await page.click("#b");
await page.waitForFunction(() => {{ const b = document.getElementById("b"); const m = document.getElementById("msg"); return b && !b.disabled && m && /上传成功/.test(m.textContent); }}, undefined, {{ timeout: 15000 }});
out.second = await page.evaluate(() => document.getElementById("msg").textContent);
out.body = (await page.evaluate(() => document.body.innerText || "")).slice(0, 400);
await task.finish({{ keep: [] }});
console.log("EGO_RESULT " + JSON.stringify(out));
"""
    env = dict(os.environ)
    env["PATH"] = f"{Path.home()}/.local/bin:" + env.get("PATH", "")
    try:
        p = subprocess.run([exe, "nodejs", "-e", js], capture_output=True,
                           text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as e:
        return None, f"ego-browser 超时：{e}"
    combined = (p.stdout or "") + "\n" + (p.stderr or "")
    for line in combined.splitlines():
        s = line.strip()
        if "EGO_RESULT " in s:
            try:
                return json.loads(s.split("EGO_RESULT ", 1)[1]), ""
            except json.JSONDecodeError as e:
                return None, f"EGO_RESULT 解析失败：{e}: {s[:300]}"
    return None, f"rc={p.returncode} out={combined[-600:]}"


# ═══════════════════════════════════════════════════════════════════════
# A · 场景/故事：真 ego-browser 上传冰箱+橱柜 → 语音补菜 → 推荐 → 自动开做
# ═══════════════════════════════════════════════════════════════════════
def test_angle_a_ego_browser_lan_upload_then_voice_only_auto_start(tmp_path):
    with _lan_server(tmp_path, token="lan-ego-tok") as (box, base, tok):
        fridge = tmp_path / "fridge.jpg"
        cabinet = tmp_path / "cabinet.jpg"
        fridge.write_bytes(_jpeg((190, 50, 40)))
        cabinet.write_bytes(_jpeg((40, 160, 70)))
        ui, _ = _make_ui(tmp_path)
        ui.page = "recipe"
        spoken: list[str] = []
        q: queue.Queue = queue.Queue()
        recommended: list[list[str]] = []
        flow = {"stage": 0, "t0": time.time(), "ego": None,
                "ego_err": "", "error": ""}

        def recognize(path, **kw):
            return _rec_fridge_cabinet(path, **kw)

        def recommend(ing):
            recommended.append(list(ing))
            return {"dishes": [DISH_TOMATO, DISH_POTATO], "message": ""}

        def live():
            try:
                if flow["stage"] == 0 and ui.upload_waiting:
                    res, err = _ego_upload_two(base, tok, [str(fridge), str(cabinet)])
                    flow["ego"], flow["ego_err"] = res, err
                    if not err:
                        q.put("还有鸡蛋、小葱")
                        flow["stage"] = 1
                elif flow["stage"] == 1 and "小葱" in ui.pool.all_names():
                    ui._touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
                    flow["stage"] = 2
                elif (flow["stage"] == 2 and not ui.upload_waiting
                      and ui.pool.sources_of("西红柿") == ["phone"]
                      and ui.pool_confirm):
                    q.put("今天吃什么")
                    flow["stage"] = 3
                elif flow["stage"] == 3 and ui.dishes and ui.recipe_confirmed:
                    q.put("第一个")
                    flow["stage"] = 4
                elif flow["stage"] == 4 and ui.cook is not None and ui.cook_idx == 1:
                    q.put("下一步")
                    flow["stage"] = 5
            except Exception as e:  # noqa: BLE001
                flow["error"] = f"{type(e).__name__}: {e}"
            return None

        def done():
            if flow["error"] or flow["ego_err"]:
                return True
            if (flow["stage"] == 5 and ui.cook is not None and ui.cook_idx == 2
                    and any("第2步" in s and "鸡蛋打散" in s for s in spoken)):
                return True
            return time.time() - flow["t0"] > 35

        ui._touch.events = _press(ui.button_rects()["recipe_upload_btn"])
        board_ui.run_ui_loop(
            ui, lambda t: "", lambda p: {"normal": True},
            need_exit=done,
            **_base(tmp_path, live_frame_fn=live, voice_queue=q,
                    request_upload_fn=lambda reason, dishes: box.request(reason, dishes=dishes),
                    collect_upload_fn=lambda cur: merge_uploads(box, cur, recognize=recognize),
                    recommend_fn=recommend,
                    sinks={"voice_callout": spoken.append,
                           "log_only": lambda m: None}),
        )
        assert flow["error"] == "", flow["error"]
        assert flow["ego_err"] == "", flow["ego_err"]
        ego = flow["ego"]
        assert ego and ego["title"] == "补拍上传", ego
        assert "补拍上传" in ego["heading"] and "冰箱或橱柜" in ego["body"], ego
        assert "上传成功" in ego["first"] and "上传成功" in ego["second"], ego
        st = box.status()
        assert st["received"] == 2 and st["merged"] == 2, st
        assert ui.pool.sources_of("西红柿") == ["phone"]
        assert ui.pool.sources_of("豆腐") == ["phone"]
        assert ui.pool.sources_of("鸡蛋") == ["phone", "voice"]
        assert ui.pool.sources_of("小葱") == ["voice"]
        assert set(ui.pool.active_names()) == {"西红柿", "鸡蛋", "豆腐", "青菜", "小葱"}
        assert len(recommended) == 1, "语音「今天吃什么」只确认推荐一次"
        assert set(recommended[0]) == {"西红柿", "鸡蛋", "豆腐", "青菜", "小葱"}
        assert ui.page == "recipe" and ui.dish_idx == 0
        assert ui.cook is not None and ui.cook_idx == 2
        assert ui.cook_step == "鸡蛋打散炒熟盛出"
        spoken_txt = "\n".join(spoken)
        assert "可以做" in spoken_txt and "第一个" in spoken_txt, spoken
        assert "西红柿炒鸡蛋" in spoken_txt and "西红柿切块" in spoken_txt, spoken
        assert "鸡蛋打散炒熟盛出" in spoken_txt, spoken
        ev = _events(tmp_path)
        kinds = [e["event"] for e in ev]
        assert "upload_requested" in kinds and "upload_merged" in kinds
        assert "voice_added" in kinds and "pool_confirmed" in kinds
        assert kinds.index("upload_merged") < kinds.index("pool_confirmed")
        assert kinds.index("pool_confirmed") < kinds.index("voice_select")
        assert kinds.index("voice_select") < kinds.index("recipe_start")
        assert any(e["event"] == "recipe_start" and e.get("via") == "voice" for e in ev)
        assert any(e["event"] == "voice_cook_cmd" and e["text"] == "下一步" for e in ev)
        audit_path = tmp_path / "audit.jsonl"
        assert audit_log.verify_audit_chain(audit_path)["ok"]
        assert audit_log.verify_photos(audit_path)["ok"]
        entries = audit_log.read_audit(audit_path)
        assert any(e["kind"] == "pool" and e["action"] == "confirm" for e in entries)
        assert any(e["kind"] == "select" and e["action"] == "choose" for e in entries)


# ═══════════════════════════════════════════════════════════════════════
# B · 用户旅程：点击 vs 语音选菜等价；确认门与拒绝边界
# ═══════════════════════════════════════════════════════════════════════
def test_angle_b_click_and_voice_selection_paths_are_equivalent(tmp_path):
    dishes = [DISH_TOMATO, DISH_POTATO]

    # ---- 语音路径：刚口述食材时还没推荐（确认门）→ 语音确认 → 换一道 → 拒选 → 报菜名开做
    vtmp = tmp_path / "voice"
    vtmp.mkdir()
    ui, _ = _make_ui(vtmp)
    ui.page = "recipe"
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    rec_calls: list[list[str]] = []
    flow = {"stage": 0, "t0": time.time(), "error": ""}

    def recommend(ing):
        rec_calls.append(list(ing))
        return {"dishes": dishes, "message": ""}

    def live():
        try:
            if flow["stage"] == 0 and set(ui.pool.active_names()) == {"土豆", "青椒"}:
                assert not rec_calls, "未显式确认前不得自动推荐"
                assert ui.pool_confirm and not ui.dishes
                flow["stage"] = 1
                q.put("确认看推荐")
            elif (flow["stage"] == 1 and ui.dishes and ui.recipe_confirmed
                  and len(rec_calls) == 1):
                q.put("换一道")
                flow["stage"] = 2
            elif flow["stage"] == 2 and ui.dish_idx == 1 and ui.cook is None:
                q.put("不要第一个")
                flow["stage"] = 3
            elif (flow["stage"] == 3
                  and any(e["event"] == "voice_select_rejected"
                          for e in _events(vtmp))):
                assert ui.dish_idx == 1 and ui.cook is None
                q.put("就做酸辣土豆丝")
                flow["stage"] = 4
            elif flow["stage"] == 4 and ui.cook is not None and ui.cook_idx == 1:
                q.put("换一道")
                flow["stage"] = 5
            elif (flow["stage"] == 5 and ui.cook is None and ui.dish_idx == 0
                  and ui.dishes):
                q.put("开始")
                flow["stage"] = 6
        except Exception as e:  # noqa: BLE001
            flow["error"] = f"{type(e).__name__}: {e}"
        return None

    def done():
        if flow["error"]:
            return True
        if (flow["stage"] == 6 and ui.cook is not None and ui.cook_idx == 1
                and any("西红柿切块" in s for s in spoken)):
            return True
        return time.time() - flow["t0"] > 12

    ui._touch.events = _press(ui.button_rects()["recipe_voice_btn"])
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base(vtmp, live_frame_fn=live, voice_queue=q,
                listen_fn=lambda on_tick=None: "还有土豆、青椒",
                recommend_fn=recommend,
                sinks={"voice_callout": spoken.append,
                       "log_only": lambda m: None}),
    )
    assert flow["error"] == "", flow["error"]
    assert rec_calls and rec_calls[0] == ["土豆", "青椒"]
    assert ui.dishes and ui.dish_idx == 0
    assert ui.cook is not None and ui.cook_step == "西红柿切块"
    vev = _events(vtmp)
    events = [e["event"] for e in vev]
    assert events.index("voice_added") < events.index("pool_confirmed")
    assert sum(1 for e in vev if e["event"] == "pool_confirmed") == 1
    assert any(e["event"] == "voice_select_rejected" for e in vev)
    assert any(e["event"] == "voice_select" and e["dish"] == "酸辣土豆丝" for e in vev)
    assert any(e["event"] == "recipe_switch_dish" for e in vev)
    assert any(e["event"] == "recipe_start" and e.get("via") == "voice" for e in vev)
    assert any("不做西红柿炒鸡蛋" in s for s in spoken), spoken

    # ---- 点击路径：确认看推荐 → 换一道 → 开始教学（应到同菜同步骤，审计一致）
    ctmp = tmp_path / "click"
    ctmp.mkdir()
    ui2, _ = _make_ui(ctmp)
    ui2.page = "recipe"
    ui2.add_ingredients(["土豆", "青椒"], "camera")
    rec2: list[list[str]] = []
    cflow = {"stage": 0, "t0": time.time(), "error": ""}

    def click_live():
        try:
            if cflow["stage"] == 0 and ui2.dishes and ui2.recipe_confirmed:
                ui2._touch.events.extend(_press(ui2.button_rects()["recipe_next_dish"]))
                cflow["stage"] = 1
            elif cflow["stage"] == 1 and ui2.dish_idx == 1 and ui2.cook is None:
                ui2._touch.events.extend(_press(ui2.button_rects()["recipe_step"]))
                cflow["stage"] = 2
        except Exception as e:  # noqa: BLE001
            cflow["error"] = f"{type(e).__name__}: {e}"
        return None

    def done_click():
        if cflow["error"]:
            return True
        if cflow["stage"] == 2 and ui2.cook is not None and ui2.cook_idx == 1:
            return True
        return time.time() - cflow["t0"] > 8

    ui2._touch.events.extend(_press(ui2.button_rects()["recipe_confirm"]))
    board_ui.run_ui_loop(
        ui2, lambda t: "", lambda p: {"normal": True},
        need_exit=done_click,
        **_base(ctmp, live_frame_fn=click_live,
                recommend_fn=lambda ing: (rec2.append(list(ing))
                                          or {"dishes": dishes, "message": ""}),
                sinks={"log_only": lambda m: None}),
    )
    assert cflow["error"] == "", cflow["error"]
    assert rec2 == [["土豆", "青椒"]]
    assert ui2.dish_idx == 1 and ui2.cook_step == "土豆切丝泡水"
    cev = _events(ctmp)
    assert any(e["event"] == "recipe_switch_dish" for e in cev)
    assert any(e["event"] == "recipe_start" for e in cev)
    assert ui2.cook_step == "土豆切丝泡水"


# ═══════════════════════════════════════════════════════════════════════
# C · 用户时序：做菜中连续语音（去重/否定/重复/进度/切步）不跳步
# ═══════════════════════════════════════════════════════════════════════
def test_angle_c_voice_timing_noise_negation_repeat_and_switch(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["青椒", "猪肉"], "camera")
    ui.set_dishes([DISH_PEPPER], "")
    ui.recipe_confirmed = True
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    flow = {"stage": 0, "t0": time.time(), "error": ""}

    def live():
        try:
            if flow["stage"] == 0 and ui.cook is None:
                q.put("第一个")
                flow["stage"] = 1
            elif flow["stage"] == 1 and ui.cook is not None and ui.cook_idx == 1:
                q.put("下一步")
                q.put("下一步")           # ASR 复读：1.2s 防抖窗内只推进一步
                flow["stage"] = 2
            elif (flow["stage"] == 2 and ui.cook_idx == 2
                  and sum(1 for e in _events(tmp_path)
                          if e["event"] == "voice_cook_cmd"
                          and e["text"] == "下一步") >= 2):
                q.put("先别继续")
                flow["stage"] = 3
            elif (flow["stage"] == 3
                  and any("先不往下走" in s for s in spoken)):
                assert ui.cook_idx == 2
                q.put("重复")
                flow["stage"] = 4
            elif (flow["stage"] == 4
                  and any("重复一遍" in s and "腌制入味" in s for s in spoken)):
                q.put("还要多久")
                flow["stage"] = 5
            elif (flow["stage"] == 5
                  and any("做到第2步" in s and "当前：腌制入味" in s
                          and "本步计时还有约" in s for s in spoken)):
                q.put("换到第4步")
                flow["stage"] = 6
        except Exception as e:  # noqa: BLE001
            flow["error"] = f"{type(e).__name__}: {e}"
        return None

    def done():
        if flow["error"]:
            return True
        if (flow["stage"] == 6 and ui.cook is not None and ui.cook.idx == 4
                and any("第4步" in s and "出锅装盘" in s for s in spoken)):
            return True
        return time.time() - flow["t0"] > 12

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base(tmp_path, live_frame_fn=live, voice_queue=q,
                sinks={"voice_callout": spoken.append,
                       "log_only": lambda m: None}),
    )
    assert flow["error"] == "", flow["error"]
    assert ui.cook is not None and ui.cook.idx == 4 and ui.cook_step == "出锅装盘"
    ev = _events(tmp_path)
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [c["text"] for c in cmds[:6]] == [
        "下一步", "下一步", "先别继续", "重复", "还要多久", "换到第4步"]
    dup = [c for c in cmds if c["text"] == "下一步"]
    assert dup[0]["deduped"] is False and dup[1]["deduped"] is True
    assert all(c["idx"] == 2 for c in cmds if c["text"] in ("下一步", "先别继续", "重复", "还要多久"))
    assert not any("第3步" in s for s in spoken), spoken
    assert any("第4步" in s and "出锅装盘" in s for s in spoken), spoken


# ═══════════════════════════════════════════════════════════════════════
# D · 厨房时序：计时到点 → 流程问答 → 重做该步重挂计时 → 做完
# ═══════════════════════════════════════════════════════════════════════
def test_angle_d_kitchen_timeline_timer_rearm_and_process_questions(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["青椒", "猪肉"], "camera")
    ui.set_dishes([DISH_PEPPER], "")
    ui.recipe_confirmed = True
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    flow = {"stage": 0, "t0": time.time(), "error": "", "asked_at": 0.0,
            "armed_at": 0.0, "second_arm_at": 0.0}

    def timer_events():
        return [e for e in _events(tmp_path)
                if e["event"] == "cook_timer" and 2 in (e.get("fired") or [])]

    def live():
        try:
            if flow["stage"] == 0 and ui.cook is None:
                q.put("第一个")
                flow["stage"] = 1
            elif flow["stage"] == 1 and ui.cook is not None and ui.cook_idx == 1:
                q.put("下一步")
                flow["stage"] = 2
            elif (flow["stage"] == 2 and ui.cook_idx == 2
                  and any("第2步" in s and "计时30秒" in s for s in spoken)):
                q.put("然后呢")
                flow["stage"] = 3
            elif (flow["stage"] == 3
                  and any("做到第2步" in s and "当前：腌制入味" in s
                          and "下一步：下锅滑炒" in s and "本步计时还有约" in s
                          for s in spoken)):
                # 模拟厨房 30s 墙钟流逝：首次到点只响一次
                if not flow["armed_at"]:
                    ui.cook._t0 -= 45.0
                    flow["armed_at"] = time.time()
                flow["stage"] = 4
            elif (flow["stage"] == 4 and len(timer_events()) == 1
                  and any("第2步的计时到了" in s and "该下锅滑炒了" in s for s in spoken)
                  and time.time() - flow["armed_at"] > 0.25):
                assert len(timer_events()) == 1, "计时器只能响一次"
                q.put("换到第2步")         # 显式重做该步 → 重新挂满 30s
                flow["stage"] = 5
            elif (flow["stage"] == 5 and ui.cook.idx == 2
                  and any("第2步" in s and "计时30秒" in s for s in spoken[-3:])):
                if not flow["second_arm_at"]:
                    ui.cook._t0 -= 45.0
                    flow["second_arm_at"] = time.time()
                flow["stage"] = 6
            elif (flow["stage"] == 6 and len(timer_events()) == 2
                  and sum(1 for s in spoken if "第2步的计时到了" in s) >= 2
                  and time.time() - flow["second_arm_at"] > 0.25):
                q.put("换到第3步")
                flow["stage"] = 7
            elif flow["stage"] == 7 and ui.cook.idx == 3:
                q.put("换到第4步")
                flow["stage"] = 8
            elif flow["stage"] == 8 and ui.cook.idx == 4:
                q.put("下一步")
                flow["stage"] = 9
        except Exception as e:  # noqa: BLE001
            flow["error"] = f"{type(e).__name__}: {e}"
        return None

    def done():
        if flow["error"]:
            return True
        if (flow["stage"] == 9 and ui.cook is not None and ui.cook.done
                and any("做好了" in s for s in spoken)):
            return True
        return time.time() - flow["t0"] > 16

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base(tmp_path, live_frame_fn=live, voice_queue=q,
                sinks={"voice_callout": spoken.append,
                       "log_only": lambda m: None}),
    )
    assert flow["error"] == "", flow["error"]
    assert ui.cook is not None and ui.cook.done is True
    assert len(timer_events()) == 2, timer_events()
    assert sum(1 for s in spoken if "第2步的计时到了" in s) == 2, spoken
    audit_path = tmp_path / "audit.jsonl"
    assert audit_log.verify_audit_chain(audit_path)["ok"]
    entries = audit_log.read_audit(audit_path)
    assert any(e["kind"] == "cook" and e["action"] == "done" for e in entries)


# ═══════════════════════════════════════════════════════════════════════
# E · Casual interactions：闲聊/否定纠错/改食材/语音切页
# ═══════════════════════════════════════════════════════════════════════
def test_angle_e_casual_chatter_negation_correction_and_mode_switch(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    rec_calls: list[list[str]] = []
    flow = {"stage": 0, "t0": time.time(), "error": "", "t": 0.0,
            "before_chatter": 0, "chatter_ok": False}

    def recommend(ing):
        rec_calls.append(list(ing))
        return {"dishes": [DISH_TOMATO, DISH_POTATO], "message": ""}

    def live():
        try:
            if flow["stage"] == 0 and not ui.pool.all_names():
                flow["before_chatter"] = len(spoken)
                q.put("今天天气不错")
                flow["t"] = time.time()
                flow["stage"] = 1
            elif flow["stage"] == 1 and time.time() - flow["t"] > 0.2:
                assert not ui.pool.all_names() and not rec_calls
                flow["chatter_ok"] = len(spoken) == flow["before_chatter"]
                q.put("橱柜里没有西红柿，还有鸡蛋和土豆")
                flow["stage"] = 2
            elif (flow["stage"] == 2 and set(ui.pool.active_names()) == {"鸡蛋", "土豆"}
                  and any("已加入" in s for s in spoken)):
                assert "西红柿" not in ui.pool.all_names()
                q.put("确认看推荐")
                flow["stage"] = 3
            elif (flow["stage"] == 3 and ui.dishes and ui.recipe_confirmed
                  and len(rec_calls) == 1):
                q.put("不要第一个")
                flow["stage"] = 4
            elif (flow["stage"] == 4
                  and any(e["event"] == "voice_select_rejected"
                          for e in _events(tmp_path))):
                assert ui.cook is None and ui.dish_idx == 0
                q.put("谢谢")                # 推荐后闲聊不得改池/误选
                flow["t"] = time.time()
                flow["stage"] = 5
            elif flow["stage"] == 5 and time.time() - flow["t"] > 0.2:
                assert ui.cook is None and ui.dishes and ui.recipe_confirmed
                ui._touch.events.extend(_press(ui.button_rects()["recipe_edit_pool"]))
                flow["stage"] = 6
            elif (flow["stage"] == 6 and ui.pool_confirm and not ui.dishes
                  and not ui.recipe_confirmed):
                q.put("没有鸡蛋")
                flow["stage"] = 7
            elif (flow["stage"] == 7 and ui.pool.is_excluded("鸡蛋")
                  and any("去掉鸡蛋" in s for s in spoken)):
                assert "鸡蛋" not in ui.pool.active_names()
                q.put("还有青菜")
                flow["stage"] = 8
            elif (flow["stage"] == 8 and "青菜" in ui.pool.active_names()):
                assert ui.pool.is_excluded("鸡蛋"), "补新食材不能悄悄恢复被去掉的"
                q.put("确认看推荐")
                flow["stage"] = 9
            elif (flow["stage"] == 9 and len(rec_calls) == 2
                  and ui.dishes and ui.recipe_confirmed):
                assert "鸡蛋" not in rec_calls[-1] and "青菜" in rec_calls[-1]
                q.put("巡检")
                flow["stage"] = 10
            elif flow["stage"] == 10 and ui.page == "patrol":
                q.put("今天天气不错")         # 巡检 only-output：闲聊不动作
                q.put("菜谱")
                flow["stage"] = 11
        except Exception as e:  # noqa: BLE001
            flow["error"] = f"{type(e).__name__}: {e}"
        return None

    def done():
        if flow["error"]:
            return True
        if (flow["stage"] == 11 and ui.page == "recipe"
                and ui.dishes and ui.recipe_confirmed
                and any("进入菜谱模式" in s for s in spoken)):
            return True
        return time.time() - flow["t0"] > 12

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base(tmp_path, live_frame_fn=live, voice_queue=q,
                recommend_fn=recommend,
                sinks={"voice_callout": spoken.append,
                       "log_only": lambda m: None}),
    )
    assert flow["error"] == "", flow["error"]
    assert flow["chatter_ok"], "空厨房闲聊不应触发任何播报"
    assert rec_calls[0] == ["鸡蛋", "土豆"]
    assert rec_calls[1] == ["土豆", "青菜"]
    assert ui.pool.is_excluded("鸡蛋") and "鸡蛋" not in ui.pool.active_names()
    assert ui.dishes and ui.cook is None
    ev = _events(tmp_path)
    assert any(e["event"] == "voice_removed" and e["ingredients"] == ["鸡蛋"] for e in ev)
    assert any(e["event"] == "voice_select_rejected" for e in ev)
    assert not any(e["event"] == "voice_added" and e["text"] in ("今天天气不错", "谢谢")
                   for e in ev)
    assert any(e["event"] == "voice_mode_switch" and e["target"] == "patrol" for e in ev)
    assert any(e["event"] == "voice_mode_switch" and e["target"] == "recipe" for e in ev)


# ═══════════════════════════════════════════════════════════════════════
# F · 系统时序：并发上传/重复确认幂等 + TTS↔监听互斥 + 审计链
# ═══════════════════════════════════════════════════════════════════════
def test_angle_f_concurrent_upload_confirm_idempotent_and_audit_chain(tmp_path):
    with _lan_server(tmp_path, token="sys-tok") as (box, base, tok):
        ui, _ = _make_ui(tmp_path)
        ui.page = "recipe"
        q: queue.Queue = queue.Queue()
        spoken: list[str] = []
        watch_calls: list[str] = []
        rec_calls: list[list[str]] = []
        flow = {"stage": 0, "t0": time.time(), "error": "",
                "posts": [], "last_spoken_at": 0.0}

        def rec(path, **kw):
            return _rec_fridge_cabinet(path, **kw)

        def recommend(ing):
            rec_calls.append(list(ing))
            return {"dishes": [DISH_TOMATO, DISH_POTATO], "message": ""}

        def live():
            try:
                if flow["stage"] == 0 and ui.upload_waiting:
                    jobs = [
                        ("fridge.jpg", _jpeg((180, 40, 30))),
                        ("cabinet.jpg", _jpeg((40, 160, 70))),
                        ("fridge.jpg", _jpeg((180, 40, 30))),  # 同图并发重复
                    ]
                    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                        futs = [ex.submit(_http_post_image, base, n, d, tok)
                                for n, d in jobs]
                        flow["posts"] = [f.result() for f in futs]
                    q.put("还有鸡蛋")          # 等待补图时随口补一句
                    flow["stage"] = 1
                elif (flow["stage"] == 1 and "鸡蛋" in ui.pool.all_names()
                      and ui.upload_waiting):
                    ui._touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
                    flow["stage"] = 2
                elif (flow["stage"] == 2 and not ui.upload_waiting
                      and ui.pool.sources_of("西红柿") == ["phone"]):
                    # 并发/复读的双「今天吃什么」：只应确认推荐一次
                    q.put("今天吃什么")
                    q.put("今天吃什么")
                    flow["stage"] = 3
                elif (flow["stage"] == 3 and ui.dishes and ui.recipe_confirmed):
                    q.put("第一个")
                    q.put("第一个")           # 复读不能跳步/换菜
                    flow["stage"] = 4
                elif (flow["stage"] == 4 and ui.cook is not None and ui.cook_idx == 1
                      and any(e["event"] == "voice_cook_cmd" and e["text"] == "第一个"
                              for e in _events(tmp_path))):
                    q.put("下一步")
                    flow["stage"] = 5
            except Exception as e:  # noqa: BLE001
                flow["error"] = f"{type(e).__name__}: {e}"
            return None

        def done():
            if flow["error"]:
                return True
            if (flow["stage"] == 5 and ui.cook is not None and ui.cook_idx == 2
                    and any("第2步" in s for s in spoken)):
                flow["last_spoken_at"] = flow["last_spoken_at"] or time.time()
                if time.time() - flow["last_spoken_at"] > 0.5:
                    return True
            return time.time() - flow["t0"] > 20

        ui._touch.events = _press(ui.button_rects()["recipe_upload_btn"])
        board_ui.run_ui_loop(
            ui, lambda t: "", lambda p: {"normal": True},
            need_exit=done,
            **_base(tmp_path, live_frame_fn=live, voice_queue=q,
                    request_upload_fn=lambda reason, dishes: box.request(reason, dishes=dishes),
                    collect_upload_fn=lambda cur: merge_uploads(box, cur, recognize=rec),
                    recommend_fn=recommend,
                    watch_pause_fn=lambda: watch_calls.append("pause"),
                    watch_resume_fn=lambda: watch_calls.append("resume"),
                    sinks={"voice_callout": (lambda m: (watch_calls.append("speak"),
                                                       spoken.append(m))),
                           "log_only": lambda m: None}),
        )
        assert flow["error"] == "", flow["error"]
        posts = flow["posts"]
        assert len(posts) == 3
        oks = [p[1]["ok"] for p in posts]
        dups = [p[1]["duplicate"] for p in posts]
        assert all(oks) and dups.count(False) == 2 and dups.count(True) == 1, posts
        st = box.status()
        assert st["received"] == 2 and st["duplicates"] == 1, st
        assert len(rec_calls) == 1, f"并发重复确认只能推荐一次：{rec_calls}"
        assert set(rec_calls[0]) == {"西红柿", "鸡蛋", "豆腐", "青菜"}
        assert ui.cook is not None and ui.cook_idx == 2
        assert ui.cook_step == "鸡蛋打散炒熟盛出"
        ev = _events(tmp_path)
        kinds = [e["event"] for e in ev]
        assert kinds.count("pool_confirmed") == 1
        assert kinds.index("upload_merged") < kinds.index("pool_confirmed")
        assert kinds.index("voice_select") < kinds.index("recipe_start")
        # TTS 与常驻监听互斥：每条播报前后必须成对 pause/speak/resume
        assert watch_calls and watch_calls[0] == "pause", watch_calls
        assert watch_calls.count("speak") == len(spoken)
        assert watch_calls.count("pause") == watch_calls.count("resume"), watch_calls
        for i, tag in enumerate(watch_calls):
            if tag == "speak":
                assert i > 0 and watch_calls[i - 1] == "pause"
                assert i + 1 < len(watch_calls) and watch_calls[i + 1] == "resume"
        audit_path = tmp_path / "audit.jsonl"
        assert audit_log.verify_audit_chain(audit_path)["ok"]
        assert audit_log.verify_photos(audit_path)["ok"]
        entries = audit_log.read_audit(audit_path)
        pairs = {(e["kind"], e["action"]) for e in entries}
        assert ("pool", "add") in pairs and ("pool", "confirm") in pairs
        assert ("select", "choose") in pairs and ("cook", "start") in pairs