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
        assert "<title>灶灵 ZaoLing · 管理台</title>" in html
        assert 'class="logo"><img id="brandLogo" src="data:image/png;base64,' in html
        assert "<h1>灶灵 ZaoLing <span>管理台</span></h1>" in html
        assert "巡检模式（灶台哨兵）+ 烹饪模式（灶台私厨）+ 语音模式（带上下文的 AI 自由问答） & 后台 / 接口 / 数据 / 多端页面（手机补拍）· 同一个入口" in html
        assert "家庭站" not in html and "离开厨房也盯着灶台" not in html
        assert 'id="quickCapture"' not in html and "📷 手机补拍" not in html
        assert "手机补拍是独立页面" in html
        assert "8765" not in html

        # IA：6 个任务入口（≤6）；「拍照入本」不占 Tab，归到「菜谱与食材 → 家里的食材本」；新增「记录与报告」复核/报告
        tabs = re.findall(r'<button class="tab-btn[^"]*" data-tab="([^"]+)"[^>]*>([^<]+)</button>', html)
        assert tabs == [
            ("dashboard", "今日看板"),
            ("audit", "记录与报告"),
            ("recipes", "菜谱与食材"),
            ("presets", "场景预设"),
            ("notify", "通知与硬件"),
            ("sim", "模拟灶灵"),
        ]
        audit_part = html[html.index('id="tab-audit"'):html.index('id="tab-presets"')]
        for needle in ("记录与报告", "复核清单", "哈希链", "截图证据",
                       "btnAuditRefresh", "btnAuditHtml", "btnAuditDaily", "btnAuditCsv",
                       "auditKindFilters", "auditReviewFilters", "auditOnlyPhoto",
                       "/api/report/daily.md", "/api/export.html", "audit_reviews.json"):
            assert needle in audit_part, needle
        for needle in ("id=\"auditModal\"", "id=\"auditReviewNote\"", "复核详情", "openAuditDetail",
                       "submitAuditReview", "closeAuditDetail", "renderAuditSummary", "renderAuditList",
                       "/api/audit?", "/api/audit/photo/", "/api/review/mark", "标记已复核", "标记需跟进", "取消标记"):
            assert needle in html, needle
        assert 'id="recentEvents"' in html and "event-thumb" in html and "evThumb" in html
        assert "做菜实拍复核" in html and "evi-grid" in html
        assert "烹饪（食材池/选菜/做菜）" in html and "菜谱（食材池/选菜/做菜）" not in html
        assert "AbortController" in html and "请求超时，请稍后重试" in html and "连接中断，正在自动重试…" in html
        assert "downloadReport" in html and "导出中…" in html and "zaoling_daily.md" in html
        assert 'class="audit-head"' in html and "audit-actions-bar" in html and ".audit-head{" in html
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
        for path in ("/", "/capture", "/api/photo/status", "/api/photo/history", "/api/photo/health",
                     "/api/audit", "/api/audit/photo/x.jpg", "/api/report/daily.md", "/api/export.html"):
            st, _, body = srv.get(path)
            assert st == 401, path
            if path in ("/", "/capture"):
                assert "需要访问令牌" in body.decode("utf-8")
                assert "管理台" in body.decode("utf-8")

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
        st, _, body = srv.get("/api/audit?token=s3cret")
        assert st == 200 and json.loads(body)["ok"] is True
        st, _, _ = srv.get("/api/audit/photo/x.jpg?token=s3cret")
        assert st == 404
        st, _, body = srv.get("/api/report/daily.md?token=s3cret")
        assert st == 200 and "家庭日报" in body.decode("utf-8")
        st, out = srv.post_json("/api/review/mark", {"hash": "x", "status": "reviewed"})
        assert st == 401
        st, out = srv.post_json("/api/notify/test", {})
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


def test_audit_records_screenshot_evidence_review_and_reports(tmp_path):
    from kitchen import audit_log as audit_mod

    now = 1766380000.0
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    p1 = tmp_path / "patrol.jpg"; p1.write_bytes(_jpeg_bytes((200, 40, 30)))
    p2 = tmp_path / "cook.jpg"; p2.write_bytes(_jpeg_bytes((40, 120, 200)))
    p3 = tmp_path / "pool.jpg"; p3.write_bytes(_jpeg_bytes((40, 200, 90)))

    e_round = log.record("patrol", "round", title="巡检 · 灶台有锅", summary="灶台有锅，判定为危险",
                         photo=p1, ts=now - 7200,
                         meta={"risk": "danger", "points": 4, "via": "auto",
                               "detail": [{"name": "灶台", "normal": False, "summary": "有锅在加热", "hazards": ["干烧"]}],
                               "abnormal": ["灶台"]})
    e_cook = log.record("cook", "step", title="西红柿炒鸡蛋 · 第 2 步", summary="锅中倒油，等油热",
                        photo=p2, ts=now - 3600,
                        meta={"dish": "西红柿炒鸡蛋", "idx": 2, "total": 4, "via": "button"})
    e_pool = log.record("pool", "add", title="食材池 +1", summary="放进食材池：西红柿",
                        photo=p3, ts=now - 3000, meta={"ingredient": "西红柿"})
    e_cook_done = log.record("cook", "done", title="西红柿炒鸡蛋 · 完成", summary="4 步做完",
                             ts=now - 1800, meta={"dish": "西红柿炒鸡蛋", "done": True})
    e_select = log.record("select", "recommend", title="推荐 2 道菜", summary="西红柿炒鸡蛋、番茄汤",
                          ts=now - 1200, meta={"dishes": ["西红柿炒鸡蛋", "番茄汤"]})
    e_ack = log.record("patrol", "ack", title="我在这里确认", summary="确认灶台有人", ts=now - 600,
                       meta={"risk": "safe"})

    srv = _Server(tmp_path, now_fn=lambda: now)
    try:
        st, _, body = srv.get("/api/audit?limit=50")
        d = json.loads(body)
        assert st == 200 and d["ok"] is True
        assert d["total"] == 6
        assert d["counts"] == {"patrol": 2, "pool": 1, "select": 1, "cook": 2, "diet": 0}
        assert d["with_photo"] == 3 and d["without_photo"] == 3
        assert d["chain"] == {"ok": True, "count": 6, "broken_at": None, "reason": ""}
        assert d["photos"]["ok"] is True and d["photos"]["total"] == 3 and d["photos"]["ok_count"] == 3
        assert d["photos"]["missing"] == 0 and d["photos"]["mismatch"] == 0
        assert d["coverage"]["patrol_rounds"] == 1 and d["coverage"]["patrol_with_photo"] == 1
        assert d["coverage"]["cook_events"] == 2 and d["coverage"]["cook_with_photo"] == 1
        assert d["coverage"]["recipe_events"] == 4 and d["coverage"]["recipe_with_photo"] == 2
        assert d["coverage"]["risk_rounds"] == 1 and d["coverage"]["ack_count"] == 1
        checks = {c["id"]: c for c in d["checks"]}
        assert checks["chain"]["level"] == "ok" and checks["photos"]["level"] == "ok"
        assert checks["patrol"]["level"] == "ok" and checks["recipe"]["level"] == "warn"
        assert d["conclusion"]["level"] == "warn" and "缺图" in d["conclusion"]["label"]
        assert d["review_counts"] == {"total": 6, "reviewed": 0, "flagged": 0, "pending": 6}
        # 最新在前；带图条目返回可访问的截图文件名与校验状态
        assert [x["action"] for x in d["items"][:3]] == ["ack", "recommend", "done"]
        by_action = {x["action"]: x for x in d["items"]}
        assert by_action["round"]["photo_ok"] is True and by_action["round"]["photo_status"] == "ok"
        assert by_action["round"]["risk"] == "danger" and by_action["round"]["photo_name"].endswith(".jpg")
        assert by_action["step"]["photo_name"].endswith(".jpg") and by_action["step"]["dish"] == "西红柿炒鸡蛋"
        assert by_action["done"]["photo_status"] == "none" and by_action["done"]["photo_name"] == ""
        assert by_action["round"]["meta"]["risk"] == "danger"

        # 截图证据可通过统一鉴权端点读取，字节一致；缺失/穿越 404
        name = by_action["round"]["photo_name"]
        st, headers, raw = srv.get("/api/audit/photo/" + urllib.parse.quote(name))
        assert st == 200 and raw == p1.read_bytes()
        assert headers.get("Content-Type", "").startswith("image/jpeg")
        for bad in ("not-there.jpg", "../audit.jsonl", "..%2Faudit.jsonl"):
            st, _, _ = srv.get("/api/audit/photo/" + bad)
            assert st == 404, bad

        # 按类型 / 带图筛选 + 分页
        d = json.loads(srv.get("/api/audit?kind=recipe&limit=2&offset=0")[2])
        assert d["filtered_total"] == 4 and len(d["items"]) == 2 and d["has_more"] is True
        assert {x["kind"] for x in d["items"]} <= {"pool", "select", "cook"}
        d2 = json.loads(srv.get("/api/audit?kind=recipe&limit=2&offset=2")[2])
        assert len(d2["items"]) == 2 and d2["has_more"] is False
        d = json.loads(srv.get("/api/audit?only_photo=1")[2])
        assert d["filtered_total"] == 3 and all(x["photo_ok"] for x in d["items"])
        d = json.loads(srv.get("/api/audit?kind=patrol")[2])
        assert d["filtered_total"] == 2 and all(x["kind"] == "patrol" for x in d["items"])
        d = json.loads(srv.get("/api/audit?review=pending")[2])
        assert d["filtered_total"] == 6

        # 人工复核标记：写独立账本，可筛选，不改 audit.jsonl / 哈希链
        audit_before = (tmp_path / "audit.jsonl").read_bytes()
        st, out = srv.post_json("/api/review/mark", {"hash": e_round["hash"], "status": "reviewed",
                                                     "note": "已确认：实验中模拟干烧"})
        assert st == 200 and out["ok"] is True
        assert out["review"]["status"] == "reviewed" and out["review"]["note"] == "已确认：实验中模拟干烧"
        assert out["review_counts"] == {"total": 6, "reviewed": 1, "flagged": 0, "pending": 5}
        st, out = srv.post_json("/api/review/mark", {"hash": e_cook_done["hash"][:12], "status": "flagged",
                                                     "note": "步骤缺截图，需补齐"})
        assert st == 200 and out["hash"] == e_cook_done["hash"]
        assert out["review_counts"] == {"total": 6, "reviewed": 1, "flagged": 1, "pending": 4}
        assert (tmp_path / "audit.jsonl").read_bytes() == audit_before  # 审计链字节未变
        d = json.loads(srv.get("/api/audit?limit=50")[2])
        assert d["review_counts"] == {"total": 6, "reviewed": 1, "flagged": 1, "pending": 4}
        items = {x["hash"]: x for x in d["items"]}
        assert items[e_round["hash"]]["review"]["status"] == "reviewed"
        assert items[e_cook_done["hash"]]["review"]["status"] == "flagged"
        assert d["chain"]["ok"] is True
        d = json.loads(srv.get("/api/audit?review=reviewed")[2])
        assert d["filtered_total"] == 1 and d["items"][0]["hash"] == e_round["hash"]
        d = json.loads(srv.get("/api/audit?review=flagged")[2])
        assert d["filtered_total"] == 1 and d["items"][0]["hash"] == e_cook_done["hash"]
        d = json.loads(srv.get("/api/audit?review=pending")[2])
        assert d["filtered_total"] == 4
        # 取消标记
        st, out = srv.post_json("/api/review/mark", {"hash": e_round["hash"], "status": "unmark"})
        assert st == 200 and out["review"] is None and out["review_counts"]["reviewed"] == 0
        # 非法状态 / 不存在记录
        st, out = srv.post_json("/api/review/mark", {"hash": e_round["hash"], "status": "wat"})
        assert st == 400 and out["ok"] is False
        st, out = srv.post_json("/api/review/mark", {"hash": "0" * 64, "status": "reviewed"})
        assert st == 404 and out["ok"] is False
        st, out = srv.post_json("/api/review/mark", {"hash": "", "status": "reviewed"})
        assert st == 400 and out["ok"] is False

        # 今日家庭日报 Markdown
        st, headers, raw = srv.get("/api/report/daily.md")
        md = raw.decode("utf-8")
        assert st == 200 and "text/markdown" in headers.get("Content-Type", "")
        assert "attachment" in headers.get("Content-Disposition", "")
        assert "# 灶灵 ZaoLing · 家庭日报" in md and today_marker(md)
        for needle in ("## 今日概览", "## 证据与复核", "## 今日事件", "巡检：1 轮", "风险事件 1 次",
                       "我在这里确认 1 次", "做菜：开始", "西红柿炒鸡蛋", "哈希链", "照片证据",
                       "有截图", "无截图", "audit_reviews.json", "±30%"):
            assert needle in md, needle

        # 单文件 HTML 复盘报告包含证据截图、哈希链与截图校验
        st, headers, raw = srv.get("/api/export.html")
        report = raw.decode("utf-8")
        assert st == 200 and "text/html" in headers.get("Content-Type", "")
        for needle in ("灶灵 ZaoLing · 复盘报告", "data:image/jpeg;base64,", "巡检", "西红柿炒鸡蛋",
                       "哈希链", "照片"):
            assert needle in report, needle
        assert len(report) > 4000

        # 今日看板最近事件带截图字段（巡检/做菜截图可在首页直接看）
        d = json.loads(srv.get("/api/dashboard")[2])
        by_title = {x["title"]: x for x in d["recent_events"]}
        assert by_title["巡检 · 灶台有锅"]["photo_ok"] is True
        assert by_title["巡检 · 灶台有锅"]["photo_name"] == name
        assert by_title["西红柿炒鸡蛋 · 第 2 步"]["photo_ok"] is True
        assert by_title["西红柿炒鸡蛋 · 完成"]["photo_status"] == "none"

        # 菜谱详情：做菜步骤实拍截图进入菜谱详情
        det = json.loads(srv.get("/api/recipes/detail?name=" + urllib.parse.quote("西红柿炒鸡蛋"))[2])
        ev = det["evidence"]
        assert ev["total"] == 2 and ev["with_photo"] == 1
        rows = {x["action"]: x for x in ev["rows"]}
        assert rows["step"]["photo_ok"] is True and rows["step"]["step"] == 2
        assert rows["step"]["steps_total"] == 4 and rows["step"]["photo_name"].endswith(".jpg")
        assert rows["done"]["photo_status"] == "none"
        # 没有做菜记录的其他菜谱：evidence 为空但结构稳定
        other = json.loads(srv.get("/api/recipes?q=" + urllib.parse.quote("清炒时蔬"))[2])["items"]
        if other:
            det2 = json.loads(srv.get("/api/recipes/detail?name=" + urllib.parse.quote(other[0]["name"]))[2])
            assert det2["evidence"]["total"] == 0 and det2["evidence"]["rows"] == []
    finally:
        srv.close()


def today_marker(md: str) -> bool:
    # 固定 now=1766380000 的本地日期（UTC 为 12-22，东八区为 12-22；跨时区上限 12-23）
    return "2025-12-22" in md or "2025-12-23" in md


def test_deploy_zaoling_unifies_site_and_retires_photo_inbox_service():
    script = ROOT / "scripts" / "deploy_zaoling.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)
    text = script.read_text(encoding="utf-8")
    assert "Description=ZaoLing Unified Family Site" in text
    assert "--data-dir ${APP_DIR}/data" in text
    assert "/api/photo/health" in text and "/capture" in text
    assert "systemctl disable '${PHOTO_SERVICE}'" in text
    assert "mv /etc/systemd/system/${PHOTO_SERVICE}" in text
    assert "systemctl enable '${CONSOLE_SERVICE}'" in text
    assert "systemctl restart '${CONSOLE_SERVICE}'" in text
    # 不再生成/启动 8765 第二服务
    assert "run_photo_inbox.sh <<'SH'" not in text
    assert "cat > /etc/systemd/system/${PHOTO_SERVICE}" not in text
    assert "systemctl enable --now '${CONSOLE_SERVICE}' '${PHOTO_SERVICE}'" not in text
    assert "http://%s:${LEGACY_PHOTO_PORT}" not in text
    # 手机补拍/管理台统一打印同一个 8770 入口
    assert "手机/电脑统一入口 : http://%s:${CONSOLE_PORT}/" in text
    assert "手机补拍直达      : http://%s:${CONSOLE_PORT}/capture" in text
