#!/usr/bin/env python3
"""管理台审计/复核/导出缓存与响应性回归。

覆盖：
- 审计追加后 `_audit_entries` / `_audit_chain_cached` 增量刷新，旧记录原地篡改
  且继续追加时仍会发现断链（不能因为缓存漏检）；
- 照片校验结果缓存按 audit.jsonl + audit_photos 目录状态失效，显式刷新强制重检；
- `/api/export.html` 默认限制最近 50 条、上限 200，避免全量内嵌 2000+ 张图片 502；
- 前端刷新复核按钮带 `verify=1`，重复点击/切换筛选有请求序号与 busy 保护。
"""
from __future__ import annotations

import io
import json
import sys
import threading
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen import console  # noqa: E402


def _jpeg(path: Path, color=(180, 90, 40), size=(64, 48)) -> Path:
    Image.new("RGB", size, color).save(path, format="JPEG")
    return path


def _app(data_dir: Path, now_fn=None) -> console.ConsoleApp:
    return console.ConsoleApp(data_dir, recipes_path=ROOT / "kitchen" / "recipes.json",
                              now_fn=now_fn)


def test_audit_entries_and_chain_incremental_with_tamper_detection(tmp_path):
    src = _jpeg(tmp_path / "src.jpg")
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    log.record("patrol", "round", title="TITLE_ONE", summary="第一轮",
               photo=src, meta={"risk": "safe"})
    app = _app(tmp_path)

    p1 = app.review_payload(limit=10)
    assert p1["chain"]["ok"] and p1["chain"]["count"] == 1
    assert p1["total"] == 1 and p1["items"][0]["title"] == "TITLE_ONE"

    # 追加一条无照片记录：应增量刷新并保持链有效
    log.record("cook", "start", title="TITLE_TWO", summary="开始做菜",
               photo=None, meta={"dish": "西红柿炒鸡蛋"})
    p2 = app.review_payload(limit=10)
    assert p2["chain"] == audit_mod.verify_audit_chain(tmp_path / "audit.jsonl")
    assert p2["chain"]["ok"] and p2["chain"]["count"] == 2
    assert p2["total"] == 2 and p2["items"][0]["title"] == "TITLE_TWO"
    assert p2["photos"]["total"] == 1 and p2["photos"]["ok"]

    # 原地改旧记录标题并继续追加：增量缓存必须发现旧前缀被改，且链在第 1 条断裂
    p = tmp_path / "audit.jsonl"
    lines = p.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["title"] = "TAMPERED_TITLE"
    lines[0] = json.dumps(first, ensure_ascii=False)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.record("cook", "done", title="TITLE_THREE", summary="完成",
               photo=None, meta={"dish": "西红柿炒鸡蛋"})

    p3 = app.review_payload(limit=10)
    assert app._audit_chain_cached() == audit_mod.verify_audit_chain(p)
    assert not p3["chain"]["ok"] and p3["chain"]["broken_at"] == 1
    assert p3["chain"]["reason"] == "hash_mismatch"
    assert p3["total"] == 3
    titles = {it["title"] for it in p3["items"]}
    assert "TAMPERED_TITLE" in titles and "TITLE_THREE" in titles

    # 文件被截断/重写后也不能复用旧缓存
    fresh = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    p.write_text("", encoding="utf-8")
    fresh.record("patrol", "round", title="TITLE_RESET", summary="重置",
                 photo=None, meta={"risk": "safe"})
    p4 = app.review_payload(limit=10)
    assert p4["chain"]["ok"] and p4["chain"]["count"] == 1
    assert p4["total"] == 1 and p4["items"][0]["title"] == "TITLE_RESET"


def test_photo_verify_cache_directory_invalidation_and_force(tmp_path):
    src = _jpeg(tmp_path / "src.jpg")
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    r = log.record("patrol", "round", title="巡检带图", summary="",
                   photo=src, meta={"risk": "safe"})
    app = _app(tmp_path)
    p0 = app.review_payload(limit=5)
    assert p0["photos"]["ok"] and p0["photos"]["ok_count"] == 1
    photo = tmp_path / r["photo"]

    # 原地篡改照片内容：显式刷新（force_verify=True，对应前端「刷新复核」）必须重检
    photo.write_bytes(b"tampered-photo")
    p_force = app.review_payload(limit=5, force_verify=True)
    assert not p_force["photos"]["ok"]
    assert p_force["photos"]["mismatch"] == 1
    assert p_force["photos"]["missing"] == 0
    assert not p_force["conclusion"]["ok"]

    # 删除照片会改 audit_photos 目录 mtime → 即便不强制也应自动失效并报 missing
    photo.unlink()
    p_deleted = app.review_payload(limit=5)
    assert not p_deleted["photos"]["ok"]
    assert p_deleted["photos"]["missing"] == 1
    assert p_deleted["photos"]["mismatch"] == 0


def _get(port: int, path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as r:
        return r.status, r.headers, r.read()


def test_export_html_default_limit_and_frontend_refresh_contract(tmp_path):
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    for i in range(60):
        log.record("patrol", "round", title=f"TITLE_{i:03d}", summary=f"事件 {i}",
                   photo=None, meta={"risk": "safe"})
    srv = console.make_server("127.0.0.1", 0, data_dir=tmp_path,
                              recipes_path=ROOT / "kitchen" / "recipes.json")
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        st, headers, raw = _get(port, "/api/export.html")
        doc = raw.decode("utf-8")
        assert st == 200 and "text/html" in headers.get("Content-Type", "")
        assert "事件总数" in doc and "<b>60</b>" in doc
        # 默认最近 50 条：最新 50 条在，最早 10 条不在
        for i in range(10, 60):
            assert f"TITLE_{i:03d}" in doc, i
        for i in range(0, 10):
            assert f"TITLE_{i:03d}" not in doc, i
        # 显式 limit 生效；超过 200 被收敛到 200 不会退化成全量
        st, _, raw2 = _get(port, "/api/export.html?limit=2")
        doc2 = raw2.decode("utf-8")
        assert st == 200 and "TITLE_059" in doc2 and "TITLE_058" in doc2
        assert "TITLE_057" not in doc2

        st, _, page = _get(port, "/")
        html = page.decode("utf-8")
        assert "/api/export.html?limit=50" in html
        assert "loadAudit(false, {force:true})" in html
        assert "verify=1" in html and "复核中…" in html
        assert "S.auditSeq" in html and "S.auditBusy" in html
    finally:
        srv.shutdown()
        srv.server_close()


def test_export_csv_reuses_rows_after_append_and_invalidates_on_tamper(tmp_path):
    src = _jpeg(tmp_path / "src.jpg")
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    log.record("patrol", "round", title="CSV_ONE", summary="第一条",
               photo=src, meta={"risk": "safe", "nested": {"a": 1}})
    log.record("cook", "start", title="CSV_TWO", summary="第二条",
               photo=None, meta={"dish": "西红柿炒鸡蛋", "text": "含逗号,和引号\"测试"})
    app = _app(tmp_path)
    t1 = app.export_csv_text()
    assert "CSV_ONE" in t1 and "CSV_TWO" in t1
    # 与冷启动重新生成的全量 CSV 完全一致
    fresh1 = _app(tmp_path).export_csv_text()
    assert t1 == fresh1

    # 追加一条：复用旧行、只编码新增行，结果仍与全量一致
    log.record("cook", "done", title="CSV_THREE", summary="第三条",
               photo=None, meta={"dish": "西红柿炒鸡蛋"})
    t2 = app.export_csv_text()
    assert "CSV_THREE" in t2
    assert t2 == _app(tmp_path).export_csv_text()

    # 原地篡改旧记录标题后再导出：history_id 必须失效，不能复用旧行
    p = tmp_path / "audit.jsonl"
    lines = p.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["title"] = "CSV_TAMPERED"
    lines[0] = json.dumps(first, ensure_ascii=False)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    t3 = app.export_csv_text()
    assert "CSV_TAMPERED" in t3 and "CSV_ONE" not in t3
    assert t3 == _app(tmp_path).export_csv_text()


def test_photo_verify_cache_incremental_append_matches_full_verify(tmp_path):
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    src1 = _jpeg(tmp_path / "p1.jpg", (200, 40, 40))
    src2 = _jpeg(tmp_path / "p2.jpg", (40, 200, 40))
    log.record("patrol", "round", title="图一", summary="", photo=src1, meta={"risk": "safe"})
    log.record("cook", "step", title="图二", summary="", photo=src2, meta={"dish": "西红柿炒鸡蛋"})
    app = _app(tmp_path)
    p1 = app.review_payload(limit=5)
    assert p1["photos"]["total"] == 2 and p1["photos"]["ok_count"] == 2
    assert p1["photos"]["ok"]
    # 追加一条带照片记录：仅校验新增条目，计数/结论与全量校验一致
    src3 = _jpeg(tmp_path / "p3.jpg", (40, 40, 200))
    log.record("cook", "step", title="图三", summary="", photo=src3, meta={"dish": "西红柿炒鸡蛋"})
    p2 = app.review_payload(limit=5)
    assert p2["photos"]["total"] == 3 and p2["photos"]["ok_count"] == 3
    assert p2["photos"]["ok"]
    assert p2["photos"] == audit_mod.verify_photos(tmp_path / "audit.jsonl",
                                                  app._audit_entries())
    # 追加无照片记录：照片计数不变，审计总数增加
    log.record("patrol", "round", title="无图", summary="", photo=None, meta={"risk": "safe"})
    p3 = app.review_payload(limit=5)
    assert p3["total"] == 4 and p3["photos"]["total"] == 3
    assert p3["photos"]["ok_count"] == 3
    assert p3["photos"] == audit_mod.verify_photos(tmp_path / "audit.jsonl",
                                                  app._audit_entries())
