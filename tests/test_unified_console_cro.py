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

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _jpeg_bytes(color=(180, 90, 40), size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def test_unified_single_page_capture_ipa_and_brand_harmony(tmp_path):
    srv = _Server(tmp_path, now_fn=lambda: 1766380000.0)
    try:
        st, _, root_body = srv.get("/")
        html = root_body.decode("utf-8")
        assert st == 200
        st, _, cap_body = srv.get("/capture")
        assert st == 200 and cap_body == root_body  # 同一份单文件页面，不是第二套站点

        # 品牌与单入口：深青 + 暖橙，真实 logo，一个页头
        assert "<title>灶灵 ZaoLing · 家庭站</title>" in html
        assert 'class="logo"><img id="brandLogo" src="data:image/png;base64,' in html
        assert "<h1>灶灵 ZaoLing <span>家庭站</span></h1>" in html
        assert "管理台 + 手机补拍 · 同一个入口" in html
        assert 'id="quickCapture" href="/capture"' in html
        assert "8765" not in html  # 页面不再指向第二个端口/第二套链接

        # IA：6 个任务入口、固定顺序、拍照入本 Tab 与深链自动选中
        tabs = re.findall(r'<button class="tab-btn[^"]*" data-tab="([^"]+)"[^>]*>([^<]+)</button>', html)
        assert tabs == [
            ("dashboard", "今日看板"),
            ("capture", "拍照入本"),
            ("recipes", "菜谱与食材"),
            ("presets", "场景预设"),
            ("notify", "通知与硬件"),
            ("sim", "模拟灶灵"),
        ]
        assert 'id="tab-capture"' in html
        assert "function initialTab()" in html and "if(p === '/capture') return 'capture';" in html
        assert "history.replaceState(null, '', tabUrl(name))" in html
        assert "_quickCap.href = tabUrl('capture')" in html
        assert "copyCaptureLink" in html and "captureUrl()" in html
        assert "/capture" in html and "'/capture'" in html

        # 拍照入本复用统一站鉴权/同源 API，并保持与 App 一致的家庭语言
        assert 'type="file" accept="image/*" capture="environment"' in html
        assert "/api/photo/upload" in html and "/api/photo/status" in html
        assert "/api/photo/history" in html and "/api/photo/photo/" in html
        for phrase in (
            "同一个地址，不用另开端口或口令",
            "家里的食材本",
            "回到灶灵屏幕点「收补图」",
            "拍冰箱 / 橱柜",
            "已经记进食材本的照片",
            "技术计数（排障用）",
        ):
            assert phrase in html, phrase
        assert "X-Console-Token" in html
        assert "eval(" not in html
        assert "<script src=" not in html and "cdn." not in html.lower()

        # CRO 触及：主 CTA 层级、空数据下一步、触控热区（≥44px）与 aria
        assert "先拍一张补食材" in html and "去模拟灶灵体验" in html
        assert "if(quick) quick.style.display = (name === 'capture') ? 'none' : '';" in html
        assert ".tab-btn{min-height:44px}" in html
        assert 'aria-label="打开手机补拍页"' in html
        assert 'aria-selected="true"' in html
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
        assert st == 200 and "拍照入本" in body.decode("utf-8")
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
