#!/usr/bin/env python3
"""事件模型与 JSONL 落盘 —— 满足赛事「过程可查、材料可复现」。

每条事件 = 一次「感知→判断→处置」的完整证据链：
    画面文件 + 模型判定 JSON + 置信度 + 实际动作 + 时间戳。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Event:
    ts: float
    source: str                 # vision | voice | sensor
    position: str               # kitchen | living | door
    scene: str
    hazard: str = ""
    confidence: str = ""         # 高/中/低
    score: float = 0.0
    verdict: dict = field(default_factory=dict)
    actions: list = field(default_factory=list)
    evidence: str = ""          # 画面文件路径
    note: str = ""
    prev_hash: str = ""         # 链式证据：上一条事件的 hash
    hash: str = ""              # 本条 hash = sha256(prev_hash + 正文)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    def payload(self) -> str:
        """参与 hash 计算的正文（不含 prev_hash / hash 自身）。"""
        d = asdict(self)
        d.pop("prev_hash", None)
        d.pop("hash", None)
        return json.dumps(d, ensure_ascii=False, sort_keys=True)


def _event_hash(prev_hash: str, event: Event) -> str:
    return hashlib.sha256((prev_hash + event.payload()).encode()).hexdigest()


def _last_hash(log_path: str | Path) -> str:
    p = Path(log_path)
    if not p.exists():
        return ""
    lines = [l for l in p.read_text().splitlines() if l.strip()]
    if not lines:
        return ""
    try:
        last = json.loads(lines[-1])
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ""
    val = last.get("hash", "") if isinstance(last, dict) else ""
    return val if isinstance(val, str) else ""


def append_event(log_path: str | Path, event: Event) -> str:
    """追加并串链；返回本条 hash。

    2026-12-18 并发探针修：读「最后一条 hash」与追加是两步，两个写入者交错时会
    基于同一 prev_hash 各自成链（实测 4 线程 ×25 条 → 第 2 行起断链）。整段
    「读-算-写」置于排他文件锁内（macOS/Linux flock；单进程时序不受影响）。
    探针 H2：断电可能截在多字节汉字中间（不是合法 UTF-8），按字节读写、
    逐行解码，坏尾行按空链续写，绝不让编码异常拖垮后续采集。
    """
    p = Path(log_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a+b") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.seek(0)
            raw = f.read()
            lines = [l for l in raw.splitlines() if l.strip()]
            prev_hash = ""
            if lines:
                try:
                    last = json.loads(lines[-1].decode("utf-8"))
                    raw_prev = last.get("hash", "") if isinstance(last, dict) else ""
                    # 探针 Y1：OTA/坏盘行可能把 hash 写成 null/数字/列表；旧实现
                    # 直接拿它做 prev_hash + payload → TypeError，之后整条证据链
                    # 永久写不进去。非字符串按空链续写，断点仍由 verify_chain 报告。
                    prev_hash = raw_prev if isinstance(raw_prev, str) else ""
                except (UnicodeDecodeError, json.JSONDecodeError):
                    prev_hash = ""          # 半行崩溃（含截断汉字）残留：按空链续写
            # 半行残行没有换行符结尾：先补一个换行再写（探针 N3/H2）。
            if raw and not raw.endswith(b"\n"):
                f.write(b"\n")
            event.prev_hash = prev_hash
            event.hash = _event_hash(prev_hash, event)
            f.write((event.to_json() + "\n").encode("utf-8"))
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    return event.hash


def read_events(log_path: str | Path) -> list[dict]:
    p = Path(log_path)
    if not p.exists():
        return []
    out = []
    for bline in p.read_bytes().splitlines():
        if not bline.strip():
            continue
        # 半行崩溃残留（含截断在多字节 UTF-8 中间的字节，探针 H2）跳过而不是
        # 拖垮简报；链断点交给 verify_chain 报告
        try:
            out.append(json.loads(bline.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            print(f"[kitchen] 跳过坏行：{bline[:80]!r}", file=sys.stderr)
    return out

def verify_chain(log_path: str | Path) -> dict:
    """复核证据链完整性：ok / broken_at（行号，1 起）。

    坏行（崩溃残留的半行 JSON）报 broken_at 而不是抛异常——复核工具
    面对被破坏的输入必须给出诊断（2026-12-18 探针 X4 修）。
    """
    p = Path(log_path)
    if not p.exists():
        return {"ok": True, "count": 0, "broken_at": None}
    events, raws = [], [l for l in p.read_bytes().splitlines() if l.strip()]
    for i, bline in enumerate(raws, 1):
        try:
            line = bline.decode("utf-8")
            obj = json.loads(line)
        except UnicodeDecodeError:
            return {"ok": False, "count": len(events), "broken_at": i,
                    "reason": "bad_utf8"}
        except json.JSONDecodeError:
            return {"ok": False, "count": len(events), "broken_at": i,
                    "reason": "bad_json"}
        if not isinstance(obj, dict):
            return {"ok": False, "count": len(events), "broken_at": i,
                    "reason": "bad_event"}
        events.append((i, obj))
    prev = ""
    for i, e in events:
        claimed = e.get("hash", "")
        # 直接对原始 dict 做规范序列化（探针 N6）：固件 OTA 后事件多出新字段时，
        # 旧复核器不能 Event(**body) 崩溃，也不能丢字段算错哈希——按原样入哈希。
        body = {k: v for k, v in e.items() if k not in ("prev_hash", "hash")}
        expect = hashlib.sha256(
            (prev + json.dumps(body, ensure_ascii=False, sort_keys=True)).encode()
        ).hexdigest()
        if claimed != expect or e.get("prev_hash", "") != prev:
            return {"ok": False, "count": len(events), "broken_at": i,
                    "reason": "hash_mismatch"}
        prev = claimed
    return {"ok": True, "count": len(events), "broken_at": None}


if __name__ == "__main__":
    e = Event(ts=time.time(), source="demo", position="kitchen",
              scene="演示", hazard="明火离人", confidence="高")
    append_event("/tmp/homesentry-demo.jsonl", e)
    print(read_events("/tmp/homesentry-demo.jsonl"))
