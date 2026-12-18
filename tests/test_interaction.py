"""全双工用例刁钻探针（2026-12-18 第三轮）：交互控制面 / 语音通道 / 本地模型证据。

P1 控制面语义边界：未开始就「重复」、连续 next 越界、switch 非法步、计时注入；
P2 本地 API/模型真实性证据：echo 服务器抓请求体，验证真发图且帧≤800px；
P3 语音 mimic：parse_command 口语映射 + console_sinks 真发声（不再静默 no-op）。
"""
import base64
import io
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from kitchen.cooking import (CookSession, console_sinks, load_recipes,
                             parse_command)  # noqa: E402
from kitchen.vision import analyze_image  # noqa: E402


def _dish():
    d = [r for r in load_recipes() if r.get("timers")]
    return d[0] if d else load_recipes()[0]


# ---------- P1 控制面 ----------

def test_repeat_before_start_guides_instead_of_repeating(sinks):
    s = CookSession({"name": "测试菜", "steps": ["切菜", "下锅"], "mins": 10}, sinks)
    out = s.repeat()
    assert out["step"] is None and "还没开始" in out["voice"]


def test_next_spam_past_end_stays_done(sinks):
    d = {"name": "快菜", "steps": ["一", "二"], "mins": 5}
    s = CookSession(d, sinks)
    s.start()
    s.next(); s.next()
    out = s.next()                      # 越界
    assert out["done"] is True and "做好了" in out["voice"]
    out2 = s.next()                     # 再喊下一步：保持完成，不复活步骤
    assert out2["done"] is True and out2["step"] is None


def test_switch_out_of_range_refused_and_valid_jump_lands(sinks):
    d = {"name": "跳步菜", "steps": ["一", "二", "三"], "mins": 9}
    s = CookSession(d, sinks)
    bad = s.switch(99)
    assert "没有第99步" in bad["voice"]
    ok = s.switch(2)
    assert "第2步" in ok["voice"] and s.idx == 2
    nxt = s.next()
    assert "第3步" in nxt["voice"] and s.idx == 3


def test_timer_attached_to_matching_step(sinks):
    s = CookSession(_dish(), sinks)
    s.start()
    hit = False
    for _ in range(len(s.steps)):
        out = s.next()
        if out.get("timer"):
            assert out["timer"]["sec"] > 0
            hit = True
    if s.timers:
        assert hit


# ---------- P3 语音指令解析 + 发声 ----------

@pytest.mark.parametrize("text,act,arg", [
    ("下一步", "next", None), ("那就下一步吧", "next", None),
    ("继续吧", "next", None), ("开始", "next", None),
    ("重复", "repeat", None), ("再说一遍", "repeat", None),
    ("换第3步", "switch", 3), ("跳到2", "switch", 2), ("切到第一个", "unknown", None),
    ("还要多久", "status", None), ("做到哪了", "status", None),
    ("今天天气不错", "unknown", None), ("", "empty", None),
])
def test_parse_command(text, act, arg):
    assert parse_command(text) == (act, arg)


def test_console_sinks_actually_emit(capsys):
    sinks = console_sinks()
    s = CookSession({"name": "发声菜", "steps": ["第一步"], "mins": 3}, sinks)
    s.start()
    out = capsys.readouterr().out
    assert "【语音】" in out and "发声菜" in out
    assert "【屏幕】" in out


# ---------- P2 本地 API 证据：echo 服务器抓请求 ----------

class _Echo(BaseHTTPRequestHandler):
    last_body = None

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        type(self).last_body = self.rfile.read(n)
        resp = {"choices": [{"message": {
            "content": '{"scene":"e2e","hazards":[],"normal":true}'}}]}
        payload = json.dumps(resp).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


def test_analyze_sends_real_compressed_frame_to_local_api():
    srv = HTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        api = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"
        v = analyze_image(str(ROOT / "tests/fixtures/ingredients2.jpg"), api=api,
                          model="fake-model", timeout=10)
        assert v["normal"] is True                      # 响应解析链路通
        body = json.loads(_Echo.last_body.decode())     # 证明请求真的发出且带真载荷
        content = body["messages"][0]["content"]
        img = next(c for c in content if c["type"] == "image_url")["image_url"]["url"]
        assert img.startswith("data:image/jpeg;base64,")
        raw = base64.b64decode(img.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as im:
            assert max(im.size) <= 800                  # 红线在请求体上坐实
        assert body["model"] == "fake-model"
    finally:
        srv.shutdown()


@pytest.fixture
def sinks():
    return {"voice": lambda m: None, "screen": lambda m: None}
