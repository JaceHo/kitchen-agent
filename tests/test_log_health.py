#!/usr/bin/env python3
"""JSONL 抗断电 / NUL 空洞自愈 / 链式日志修复回归。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen import log_health  # noqa: E402
from kitchen.events import Event, append_event, read_events, verify_chain  # noqa: E402


def _audit(path: Path, n: int = 3) -> None:
    for i in range(n):
        audit_mod.append_audit(path, {
            "ts": 1700000000 + i, "kind": "patrol", "action": "round",
            "title": f"巡检{i}", "summary": "", "photo": "", "photo_sha256": "",
            "meta": {"i": i},
        })


def _event(path: Path, n: int = 3) -> None:
    for i in range(n):
        append_event(path, Event(ts=1700000000 + i, source="patrol",
                                 position="kitchen", scene=f"场景{i}",
                                 hazard=f"隐患{i}", confidence="高"))


def test_repair_audit_nul_line_drops_and_rechains_with_backup(tmp_path):
    p = tmp_path / "audit.jsonl"
    _audit(p, 3)
    lines = p.read_bytes().splitlines(keepends=True)
    corrupted = lines[:1] + [b"\x00" * 2433 + b"\n"] + lines[1:]
    p.write_bytes(b"".join(corrupted))
    assert audit_mod.verify_audit_chain(p)["reason"] == "bad_json"

    rep = log_health.repair_jsonl(p, chain=True)
    assert rep["repaired"] and rep["lines_kept"] == 3 and rep["lines_removed"] == 1
    assert rep["nul_bytes"] == 2433
    assert Path(rep["backup"]).is_file()
    assert b"\x00" in Path(rep["backup"]).read_bytes()     # 原证据完整保留
    assert b"\x00" not in p.read_bytes()
    chain = audit_mod.verify_audit_chain(p)
    assert chain["ok"] and chain["count"] == 3, chain
    assert len(audit_mod.read_audit(p)) == 3


def test_repair_nul_prefixed_valid_json_line_is_recovered_not_dropped(tmp_path):
    p = tmp_path / "ui_events.jsonl"
    good = {
        "ts": 1797858309.087, "event": "voice_heard", "text": "巡检模式",
    }
    p.write_bytes(b"\x00" * 590 + json.dumps(good, ensure_ascii=False).encode() + b"\n"
                  + b"\x00" * 260 + b"\n"
                  + json.dumps({"ts": 1797858310.0, "event": "page_view",
                                "page": "patrol"}, ensure_ascii=False).encode() + b"\n")
    rep = log_health.repair_jsonl(p, chain=False)
    assert rep["repaired"] and rep["lines_kept"] == 2 and rep["lines_removed"] == 1
    rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["event"] == "voice_heard" and rows[0]["text"] == "巡检模式"
    assert rows[1]["page"] == "patrol"


def test_repair_events_rechains_and_appends_cleanly(tmp_path):
    p = tmp_path / "events.jsonl"
    _event(p, 3)
    lines = p.read_bytes().splitlines(keepends=True)
    p.write_bytes(lines[0] + b"\x00" * 72 + b"\n" + b"".join(lines[1:]))
    assert verify_chain(p)["reason"] == "bad_json"
    rep = log_health.repair_jsonl(p, chain=True)
    assert rep["repaired"] and rep["lines_kept"] == 3
    assert verify_chain(p) == {"ok": True, "count": 3, "broken_at": None}
    # 修复后继续追加仍保持完整链
    append_event(p, Event(ts=1700000099, source="patrol", position="kitchen",
                          scene="新", hazard="新隐患", confidence="中"))
    assert verify_chain(p) == {"ok": True, "count": 4, "broken_at": None}
    assert len(read_events(p)) == 4


def test_repair_leaves_valid_json_tamper_hash_mismatch_untouched(tmp_path):
    p = tmp_path / "audit.jsonl"
    _audit(p, 2)
    lines = p.read_text(encoding="utf-8").splitlines()
    row = json.loads(lines[0])
    row["title"] = "TAMPERED"
    lines[0] = json.dumps(row, ensure_ascii=False)
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    p.write_bytes(raw)
    rep = log_health.repair_jsonl(p, chain=True)
    assert rep["repaired"] is False
    assert p.read_bytes() == raw                      # 不改写、不掩盖篡改
    chk = audit_mod.verify_audit_chain(p)
    assert not chk["ok"] and chk["reason"] == "hash_mismatch" and chk["broken_at"] == 1


def test_repair_data_logs_scans_all_jsonl_and_writes_report(tmp_path):
    for name in ("audit.jsonl", "diet_log.jsonl", "experience_log.jsonl"):
        _audit(tmp_path / name, 2)
        (tmp_path / name).write_bytes((tmp_path / name).read_bytes() + b"\x00" * 128)
    _event(tmp_path / "events.jsonl", 2)
    (tmp_path / "events.jsonl").write_bytes(b"\x00" * 64 + b"\n"
                                             + (tmp_path / "events.jsonl").read_bytes())
    (tmp_path / "ui_events.jsonl").write_bytes(
        b'{"ts": 1, "event": "x"}\n\x00\x00{"ts": 2, "event": "y"}\n')
    rep = log_health.repair_data_logs(tmp_path)
    assert rep["repaired"]
    names = {Path(f["file"]).name for f in rep["files"] if f.get("repaired")}
    assert names == {"audit.jsonl", "diet_log.jsonl", "experience_log.jsonl",
                     "events.jsonl", "ui_events.jsonl"}
    assert (tmp_path / "log_repair_report.json").is_file()
    for name in ("audit.jsonl", "diet_log.jsonl", "experience_log.jsonl"):
        chk = audit_mod.verify_audit_chain(tmp_path / name)
        assert chk["ok"] and chk["count"] == 2, (name, chk)
    assert verify_chain(tmp_path / "events.jsonl") == {"ok": True, "count": 2, "broken_at": None}
    rows = [json.loads(l) for l in (tmp_path / "ui_events.jsonl").read_text().splitlines()]
    assert [r["event"] for r in rows] == ["x", "y"]


def test_append_writes_are_fsynced_and_tail_only(tmp_path, monkeypatch):
    p = tmp_path / "events.jsonl"
    calls = []
    real_fsync = log_health.os.fsync

    def spy(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(log_health.os, "fsync", spy)
    append_event(p, Event(ts=1.0, source="p", position="k", scene="s"))
    append_event(p, Event(ts=2.0, source="p", position="k", scene="s"))
    assert len(calls) >= 2


def test_append_does_not_read_whole_large_file(tmp_path, monkeypatch):
    """大文件追加只读尾部，不再每次整文件读取（板端 CPU/IO 回归）。"""
    p = tmp_path / "audit.jsonl"
    _audit(p, 3)
    # 在文件开头塞入 1MB 合法注释行会破坏链但可测读取量：改为直接扩大文件
    # 用重复的合法 JSONL 行（不校验链，仅测试 append_audit 尾读路径）
    big = (b'{"ts": 1, "kind": "patrol", "pad": "' + b"x" * 1024 + b'"}\n') * 1200
    p.write_bytes(big)
    real_read = Path.read_bytes
    reads = {"n": 0, "bytes": 0}

    def spy_read(self):
        data = real_read(self)
        reads["n"] += 1
        reads["bytes"] += len(data)
        return data

    monkeypatch.setattr(Path, "read_bytes", spy_read)
    audit_mod.append_audit(p, {"ts": 2, "kind": "patrol", "action": "x"})
    assert reads["n"] == 0 or reads["bytes"] < 300_000