#!/usr/bin/env python3
"""事件哈希链：追加串链、复核完整、篡改可检出。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel.events import Event, append_event, verify_chain

LOG = "/tmp/homesentry-test-chain.jsonl"


def _mk(i):
    return Event(ts=1700000000 + i, source="vision", position="kitchen",
                 scene=f"场景{i}", hazard="", confidence="低")


def test_chain_ok():
    Path(LOG).unlink(missing_ok=True)
    h1 = append_event(LOG, _mk(1))
    h2 = append_event(LOG, _mk(2))
    assert len(h1) == 64 and len(h2) == 64
    res = verify_chain(LOG)
    assert res["ok"] and res["count"] == 2, res


def test_tamper_detected():
    lines = Path(LOG).read_text().splitlines()
    import json
    d = json.loads(lines[1])
    d["scene"] = "被篡改"
    lines[1] = json.dumps(d, ensure_ascii=False)
    Path(LOG).write_text("\n".join(lines) + "\n")
    res = verify_chain(LOG)
    assert not res["ok"] and res["broken_at"] == 2, res


if __name__ == "__main__":
    test_chain_ok()
    test_tamper_detected()
    print("test_events OK")
