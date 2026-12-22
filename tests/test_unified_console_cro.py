#!/usr/bin/env python3
"""统一家庭站（管理台 8770 + 手机补拍 /capture）：单入口 / 单鉴权 / CRO IA / 补拍 API 回归。"""
from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import console  # noqa: E402


class _Server:
    def __init__(self, data_dir, *, token="", now_fn=None):
        self.srv = console.make_server("127.0.0.1", 0, data_dir=data_dir,
                                       recipes_path=ROOT / "kitchen" / "recipes.json",
                                       now_fn=now_fn, token=token)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def app(self):
        return self.srv.app

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path, headers=None):
        req = urllib.request.Request(self.url(path), headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def post_raw(self, path, data: bytes, headers=None):
        h = {"Content-Type": "image/jpeg"}
        h.update(headers or {})
        req = urllib.request.Request(self.url(path), data=data, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def post_json(self, path, obj, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.url(path), data=data, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _jpeg_bytes(color=(180, 90, 40), size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def test_unified_admin_and_independent_phone_capture_page(tmp_path):
    srv = _Server(tmp_path, now_fn=lambda: 1766380000.0)
    try:
        st, _, root_body = srv.get("/")
        html = root_body.decode("utf-8")
        assert st == 200
        st, _, cap_body = srv.get("/capture")
        assert st == 200
        cap_html = cap_body.decode("utf-8")
        assert cap_body != root_body  # 手机补拍是独立页面，不再是管理台 HTML

        # 管理台品牌与单入口；页头不再放手机补拍按钮
        assert "<title>灶灵 ZaoLing · 家庭站</title>" in html
        assert 'class="logo"><img id="brandLogo" src="data:image/png;base64,' in html
        assert "<h1>灶灵 ZaoLing <span>家庭站</span></h1>" in html
        assert "管理台 + 手机补拍 · 同一个入口" in html
        assert 'id="quickCapture"' not in html and "📷 手机补拍" not in html
        assert "手机补拍是独立页面" in html
        assert "8765" not in html

        # IA：5 个任务入口；「拍照入本」不占 Tab，归到「菜谱与食材 → 家里的食材本」
        tabs = re.findall(r'<button class="tab-btn[^"]*" data-tab="([^"]+)"[^>]*>([^<]+)</button>', html)
        assert tabs == [
            ("dashboard", "今日看板"),
            ("recipes", "菜谱与食材"),
            ("presets", "场景预设"),
            ("notify", "通知与硬件"),
            ("sim", "模拟灶灵"),
        ]
        assert 'data-tab="capture"' not in html and 'id="tab-capture"' not in html
        assert 'id="pantryPanel"' in html and 'id="tab-recipes"' in html
        recipes_part = html[html.index('id="tab-recipes"'):html.index('id="tab-notify"')]
        for needle in ("家里的食材本", "拍照入本 · 电脑端导入", "pantryList", "pantryInput", "pantrySuggest",
                       "photoDetail", 'id="captureLink"', "复制手机上传链接", "刷新"):
            assert needle in recipes_part, needle
        # 管理台保留同源上传/食材本管理 + 指向独立手机页的链接
        assert 'id="captureLink" href="/capture"' in html
        assert "copyCaptureLink" in html and "captureUrl()" in html
        assert "_capLink.href = captureUrl()" in html
        assert "8765" not in html
        assert "/api/photo/upload" in html and "/api/photo/status" in html
        assert "/api/photo/history" in html and "/api/photo/photo/" in html
        assert "/api/photo/detail" in html and "/api/photo/delete" in html
        assert "/api/pantry" in html and "/api/pantry/items" in html
        assert "/api/pantry/update" in html and "/api/pantry/remove" in html
        for phrase in (
            "回到灶灵屏幕点「收补图」",
            "再选一张（冰箱 / 橱柜）",
            "已经记进食材本的照片",
            "技术计数（排障用）",
            "加入食材本",
        ):
            assert phrase in html, phrase
        assert "X-Console-Token" in html
        assert "eval(" not in html
        assert "<script src=" not in html and "cdn." not in html.lower()
        assert "先拍一张补食材" in html and "去模拟灶灵体验" in html
        assert ".tab-btn{min-height:44px}" in html
        assert 'role="tab"' in html and 'aria-selected="true"' in html
        assert "aria-label=\"家里的食材本管理\"" in html

        # 手机补拍独立页：同品牌、同上传界面语言、同源 API，但不含管理台导航/看板/食材本管理
        assert "<title>灶灵 ZaoLing · 手机补拍</title>" in cap_html
        assert 'class="logo"><img id="brandLogo" src="data:image/png;base64,' in cap_html
        assert "<h1>灶灵 ZaoLing <span>手机补拍</span></h1>" in cap_html
        assert 'name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"' in cap_html
        assert "max-width:600px" in cap_html
        for absent in ("tab-btn", 'role="tablist"', 'id="tab-recipes"', 'id="pantryPanel"',
                       'id="pantryInput"', 'id="pantryList"', "今日看板", "菜谱与食材", "模拟灶灵"):
            assert absent not in cap_html, absent
        for needle in ("家里的食材本", "type=\"file\" accept=\"image/*\" capture=\"environment\"",
                       "class=\"steps\"", 'class="shot"', "cap-upload", "prevWrap", "done",
                       "waitRows", "photoDetail", "已经记进食材本的照片", "技术计数（排障用）",
                       "/api/photo/upload", "/api/photo/status", "/api/photo/history",
                       "/api/photo/detail", "/api/photo/delete", "/api/photo/photo/",
                       "X-Console-Token", "回到灶灵屏幕点「收补图」"):
            assert needle in cap_html, needle
        assert "copyCaptureLink" not in cap_html and "captureLink" not in cap_html
        assert "eval(" not in cap_html
        assert "<script src=" not in cap_html and "cdn." not in cap_html.lower()
        assert "8765" not in cap_html
    finally:
        srv.close()


def test_unified_photo_api_upload_status_history_and_viewer(tmp_path):
    srv = _Server(tmp_path, now_fn=lambda: 1766380000.0)
    try:
        st, _, body = srv.get("/api/photo/health")
        assert st == 200 and json.loads(body)["ok"] is True
        inbox = srv.app.photo_inbox
        assert inbox.root == tmp_path / "photo_inbox"  # 复用 data_dir/photo_inbox

        img = _jpeg_bytes()
        st, out = srv.post_raw("/api/photo/upload?name=fridge.jpg", img)
        assert st == 200 and out["ok"] is True and out["duplicate"] is False
        assert Path(out["path"]).is_file()
        photo_name = Path(out["path"]).name

        # 同图重复上传按内容哈希幂等
        st, out2 = srv.post_raw("/api/photo/upload?name=again.jpg", img)
        assert st == 200 and out2["ok"] is True and out2["duplicate"] is True

        # 坏图明确拒绝，不落盘
        st, bad = srv.post_raw("/api/photo/upload?name=bad.jpg", b"not-an-image")
        assert st == 400 and bad["ok"] is False and bad["reason"] == "bad_image"
        st, empty = srv.post_raw("/api/photo/upload?name=empty.jpg", b"")
        assert st == 400 and empty["reason"] == "empty"

        st, _, body = srv.get("/api/photo/status")
        s = json.loads(body)
        assert st == 200 and s["ok"] is True
        assert s["waiting"] == 1 and s["merged"] == 0
        assert s["received"] == 1 and s["duplicates"] == 1 and s["rejected"] >= 1
        assert s["waiting_rows"][0]["photo"] == photo_name

        # 缩略图只读 + 穿越防护
        st, headers, raw = srv.get("/api/photo/photo/" + urllib.parse.quote(photo_name))
        assert st == 200 and raw.startswith(b"\xff\xd8") and "image/jpeg" in headers.get("Content-Type", "")
        st, _, _ = srv.get("/api/photo/photo/..%2F..%2Faudit.jsonl")
        assert st == 404

        # 模拟板端 collect：状态转为已并入、历史出现
        prepared = inbox.collect(prepare=False)
        assert len(prepared) == 1
        st, _, body = srv.get("/api/photo/status")
        s = json.loads(body)
        assert s["waiting"] == 0 and s["merged"] == 1 and s["waiting_rows"] == []
        st, _, body = srv.get("/api/photo/history")
        h = json.loads(body)
        assert st == 200 and h["ok"] is True and len(h["rows"]) == 1
        assert h["rows"][0]["photo"] == photo_name

        # 兼容上传别名 /upload（统一站同端口，不另起服务）
        img2 = _jpeg_bytes(color=(10, 200, 120))
        st, out3 = srv.post_raw("/upload?name=counter.jpg", img2)
        assert st == 200 and out3["ok"] is True and out3["duplicate"] is False
    finally:
        srv.close()


def test_unified_site_token_covers_pages_photo_and_upload(tmp_path):
    srv = _Server(tmp_path, token="s3cret")
    try:
        for path in ("/", "/capture", "/api/photo/status", "/api/photo/history", "/api/photo/health"):
            st, _, body = srv.get(path)
            assert st == 401, path
            if path in ("/", "/capture"):
                assert "需要访问令牌" in body.decode("utf-8")
                assert "统一站" in body.decode("utf-8")

        st, out = srv.post_raw("/api/photo/upload?name=x.jpg", _jpeg_bytes())
        assert st == 401 and out["ok"] is False

        # 统一令牌可用：URL ?token= 或 X-Console-Token，页面/补拍 API/上传全通
        st, _, body = srv.get("/capture?token=s3cret")
        assert st == 200 and "手机补拍" in body.decode("utf-8")
        st, _, body = srv.get("/api/photo/status?token=s3cret")
        assert st == 200 and json.loads(body)["ok"] is True

        img = _jpeg_bytes()
        st, out = srv.post_raw("/api/photo/upload?name=ok.jpg", img,
                               headers={"X-Console-Token": "s3cret"})
        assert st == 200 and out["ok"] is True
        name = Path(out["path"]).name
        st, _, raw = srv.get("/api/photo/photo/" + urllib.parse.quote(name) + "?token=s3cret")
        assert st == 200 and raw.startswith(b"\xff\xd8")
        st, _, _ = srv.get("/api/photo/photo/" + urllib.parse.quote(name))
        assert st == 401
        # 旧 8765 X-Token 不是新统一站的通行证
        st, _, _ = srv.get("/api/photo/status", headers={"X-Token": "camai0defefa2"})
        assert st == 401
    finally:
        srv.close()


def test_pantry_crud_and_photo_detail_delete_management(tmp_path):
    srv = _Server(tmp_path, now_fn=lambda: 1766380000.0)
    try:
        # 食材本初始为空
        st, _, body = srv.get("/api/pantry")
        assert st == 200 and json.loads(body)["count"] == 0

        # 手动加入：别名归一（番茄→西红柿）、逗号多值、去重
        st, out = srv.post_json("/api/pantry/items", {"names": "番茄，鸡蛋、西红柿", "source": "manual"})
        assert st == 200 and out["ok"] is True
        assert out["added"] == ["西红柿", "鸡蛋"]
        assert out["count"] == 2
        st, _, body = srv.get("/api/pantry")
        p = json.loads(body)
        assert [x["name"] for x in p["items"]] == ["西红柿", "鸡蛋"]
        assert p["items"][0]["source"] == "manual"
        # 持久化文件写成在 data_dir/pantry.json（不另造平行库）
        assert (tmp_path / "pantry.json").is_file()

        # 更新备注
        st, out = srv.post_json("/api/pantry/update", {"name": "西红柿", "note": "还剩 2 个"})
        assert st == 200 and out["item"]["note"] == "还剩 2 个"
        # 列表新增支持自由文本（数组元素里的中文逗号/顿号也要拆分）
        st, out = srv.post_json("/api/pantry/items", {"names": ["土豆、青椒"]})
        assert st == 200 and out["added"] == ["土豆", "青椒"]
        # 移除
        st, out = srv.post_json("/api/pantry/remove", {"name": "鸡蛋"})
        assert st == 200 and out["removed"] == "鸡蛋" and out["count"] == 3
        st, out = srv.post_json("/api/pantry/remove", {"name": "鸡蛋"})
        assert st == 404 and out["ok"] is False

        # 照片：上传 → 详情（待收） → 并入 → 历史 → 删除（历史同步消失）
        img = _jpeg_bytes(color=(20, 120, 220))
        st, up = srv.post_raw("/api/photo/upload?name=counter.jpg", img)
        assert st == 200 and up["ok"] is True
        photo = Path(up["path"]).name
        st, _, body = srv.get("/api/photo/detail?name=" + urllib.parse.quote(photo))
        det = json.loads(body)
        assert st == 200 and det["waiting"] is True and det["merged"] is False
        assert det["bytes"] == len(img) and len(det["sha256"]) == 64
        assert srv.app.photo_inbox.collect(prepare=False)
        st, _, body = srv.get("/api/photo/history")
        rows = json.loads(body)["rows"]
        assert len(rows) == 1 and rows[0]["photo"] == photo and rows[0]["bytes"] == len(img)
        st, _, body = srv.get("/api/photo/detail?name=" + urllib.parse.quote(photo))
        assert json.loads(body)["merged"] is True
        st, out = srv.post_json("/api/photo/delete", {"name": photo})
        assert st == 200 and out["ok"] is True
        assert not (tmp_path / "photo_inbox" / "inbox" / photo).exists()
        st, _, body = srv.get("/api/photo/history")
        assert json.loads(body)["rows"] == []
        st, _, _ = srv.get("/api/photo/detail?name=" + urllib.parse.quote(photo))
        assert st == 404
        # 删除不存在的/穿越路径一律 404
        st, out = srv.post_json("/api/photo/delete", {"name": "../audit.jsonl"})
        assert st == 404 and out["ok"] is False
    finally:
        srv.close()


def test_all_recipes_clickable_and_detail_modal(tmp_path):
    srv = _Server(tmp_path)
    try:
        st, _, root_body = srv.get("/")
        html = root_body.decode("utf-8")
        assert st == 200
        # 管理台菜谱卡片全部是按钮，点击打开统一详情弹层（含键盘可达）
        assert 'class="recipe recipe-open"' in html
        assert 'onclick="openRecipeDetail(this.dataset.name)"' in html
        assert 'class="ropen">查看做法' in html
        assert 'id="recipeModal" class="rmodal"' in html
        assert 'role="dialog" aria-modal="true" aria-labelledby="recipeTitle"' in html
        assert 'async function openRecipeDetail(name)' in html and 'function closeRecipe()' in html
        assert "/api/recipes/detail?name=" in html
        assert "Escape" in html
        assert ".recipe-open:hover" in html and ".recipe-open:focus-visible" in html

        st, _, body = srv.get("/api/recipes")
        data = json.loads(body)
        assert st == 200 and data["total"] == data["matched"] == len(data["items"])
        assert data["total"] >= 163  # 不再静默截断为 80 道，全部可点开
        names = [x["name"] for x in data["items"]]
        assert len(names) == len(set(names)), "菜谱名应唯一，才能按名称稳定打开详情"
        # 每一道列出的菜谱都可打开完整详情
        for i, name in enumerate(names):
            st, _, raw = srv.get("/api/recipes/detail?name=" + urllib.parse.quote(name))
            det = json.loads(raw)
            assert st == 200 and det["ok"] is True, (name, st, det)
            assert det["name"] == name
            assert isinstance(det["mins"], int) and det["mins"] > 0
            assert len(det["steps"]) == det["steps_count"] and det["steps_count"] >= 1, name
            assert all(isinstance(x, str) and x.strip() for x in det["steps"]), name
            assert isinstance(det["needs"], list) and det["needs"], name
            assert isinstance(det["timers"], list)
            if i == 0:
                assert "needs" in det and "tags" in det and "primary_ingredients" in det
        # 不存在与空名称：404
        for bad in ("不存在的菜", ""):
            st, _, raw = srv.get("/api/recipes/detail?name=" + urllib.parse.quote(bad))
            assert st == 404 and "菜谱不存在" in json.loads(raw)["error"]
    finally:
        srv.close()


def test_deploy_zaoling_unifies_site_and_retires_photo_inbox_service():
    script = ROOT / "scripts" / "deploy_zaoling.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)
    text = script.read_text(encoding="utf-8")
    assert "Description=ZaoLing Unified Family Site" in text
    assert "--data-dir ${APP_DIR}/data" in text
    assert "/api/photo/health" in text and "/capture" in text
    assert "systemctl disable '${PHOTO_SERVICE}'" in text
    assert "mv /etc/systemd/system/${PHOTO_SERVICE}" in text
    assert "systemctl enable --now '${CONSOLE_SERVICE}'" in text
    assert "systemctl restart '${CONSOLE_SERVICE}'" in text
    # 不再生成/启动 8765 第二服务
    assert "run_photo_inbox.sh <<'SH'" not in text
    assert "cat > /etc/systemd/system/${PHOTO_SERVICE}" not in text
    assert "systemctl enable --now '${CONSOLE_SERVICE}' '${PHOTO_SERVICE}'" not in text
    assert "http://%s:${LEGACY_PHOTO_PORT}" not in text
    # 手机补拍/管理台统一打印同一个 8770 入口
    assert "手机/电脑统一入口 : http://%s:${CONSOLE_PORT}/" in text
    assert "手机补拍直达      : http://%s:${CONSOLE_PORT}/capture" in text
