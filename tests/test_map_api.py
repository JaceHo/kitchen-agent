"""MAP 平台接入契约（2026-12-20）：官方 OpenAI 兼容 API 的鉴权与 URL 口径。

背景：qa profile 声称走官方 MAP API（MAP_API_BASE / MAP_MODEL），但旧实现
发请求只有 Content-Type、没有 Authorization；且官方文档给的是 base URL
（https://api.modelbest.cn/v1），本地历史配置是完整端点——不归一就会 POST
到 /v1 吃 404。这里锁死两件事：
1) 有 MAP_API_KEY（或 MODELBEST_API_KEY）时带 Authorization: Bearer；
   无 Key 时不伪造头（dev 本机 llama.cpp 原样）；
2) base（.../v1）与完整端点（.../v1/chat/completions）两种写法都归一，
   绝不 /v1/v1 双拼；/v1/models 验权地址同理。
"""
import io
import json
import os
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import settings  # noqa: E402
from kitchen.cooking import _ask_vision  # noqa: E402
from kitchen.vision import analyze_image  # noqa: E402

IMG = str(ROOT / "tests/fixtures/ingredients3.jpg")


class _Resp:
    def __init__(self, payload: bytes):
        self._buf = io.BytesIO(payload)

    def __enter__(self):
        return self._buf

    def __exit__(self, *exc):
        self._buf.close()
        return False


def _ok_payload(content: str) -> bytes:
    return json.dumps({"choices": [{"message": {"content": content}}]}).encode()


def test_url_normalization_base_and_full_endpoint():
    assert (settings.chat_completions_url("https://api.modelbest.cn/v1")
            == "https://api.modelbest.cn/v1/chat/completions")
    assert (settings.chat_completions_url("https://api.modelbest.cn/v1/")
            == "https://api.modelbest.cn/v1/chat/completions")
    assert (settings.chat_completions_url(
                "https://api.modelbest.cn/v1/chat/completions")
            == "https://api.modelbest.cn/v1/chat/completions")
    assert (settings.chat_completions_url("https://api.modelbest.cn")
            == "https://api.modelbest.cn/v1/chat/completions")
    assert (settings.chat_completions_url("http://127.0.0.1:8081/v1/chat/completions")
            == "http://127.0.0.1:8081/v1/chat/completions")
    assert settings.models_url("https://api.modelbest.cn/v1") == \
        "https://api.modelbest.cn/v1/models"
    assert settings.models_url("https://api.modelbest.cn/v1/chat/completions") == \
        "https://api.modelbest.cn/v1/models"
    assert settings.models_url("http://map.internal/v1") == \
        "http://map.internal/v1/models"


def test_api_key_env_precedence_and_headers(monkeypatch):
    monkeypatch.delenv("MAP_API_KEY", raising=False)
    monkeypatch.delenv("MODELBEST_API_KEY", raising=False)
    assert settings.model_api_key() == ""
    assert "Authorization" not in settings.api_headers()

    monkeypatch.setenv("MODELBEST_API_KEY", "sk-fallback")
    assert settings.model_api_key() == "sk-fallback"
    assert settings.api_headers()["Authorization"] == "Bearer sk-fallback"

    monkeypatch.setenv("MAP_API_KEY", "sk-primary")
    assert settings.api_headers()["Authorization"] == "Bearer sk-primary"


def test_analyze_image_sends_bearer_and_normalized_url(monkeypatch):
    monkeypatch.setenv("MAP_API_KEY", "sk-map-test")
    seen = {}

    def fake_urlopen(req, timeout=120):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["ctype"] = req.get_header("Content-type")
        return _Resp(_ok_payload(json.dumps({
            "scene": "厨房", "person_present": True, "appliances": [],
            "hazards": [], "normal": True, "summary": "ok"})))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    v = analyze_image(IMG, api="https://api.modelbest.cn/v1",
                      model="MiniCPM-V-4.7-1B")
    assert seen["url"] == "https://api.modelbest.cn/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-map-test"
    assert "application/json" in (seen["ctype"] or "")
    assert v["scene"] == "厨房"


def test_ask_vision_sends_bearer_and_no_double_v1(monkeypatch):
    monkeypatch.setenv("MAP_API_KEY", "sk-map-test")
    seen = {}

    def fake_urlopen(req, timeout=300):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        return _Resp(_ok_payload('{"ingredients":["西红柿"]}'))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = _ask_vision(IMG, "p", "https://api.modelbest.cn/v1",
                      "MiniCPM-V-4.7-1B", 100, 0.0, 5)
    assert seen["url"] == "https://api.modelbest.cn/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-map-test"
    assert "西红柿" in out


def test_qa_verify_env_hits_models_with_bearer():
    seen = {"auth": None, "path": None}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["auth"] = self.headers.get("Authorization")
            seen["path"] = self.path
            body = json.dumps({"data": [{"id": "MiniCPM-V-4.7-1B"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        env = dict(os.environ, KITCHEN_ENV="qa",
                   MAP_API_BASE=f"http://127.0.0.1:{port}/v1",
                   MAP_MODEL="MiniCPM-V-4.7-1B", MAP_API_KEY="sk-live-test",
                   PINECAM_SSH="root@pinecam.invalid")
        r = subprocess.run([sys.executable, "scripts/verify_env.py", "qa"],
                           cwd=ROOT, env=env, capture_output=True, text=True,
                           timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "MAP /v1/models 验权" in r.stdout and "PASS" in r.stdout
        # 板不在线时必须诚实 SKIP；绝不能因空 host 连到 localhost:22 误报 PASS
        assert "SKIP [qa] 设备 SSH 可达" in r.stdout
        assert "PASS [qa] 设备 SSH 可达" not in r.stdout
        assert seen["path"] == "/v1/models"
        assert seen["auth"] == "Bearer sk-live-test"
        assert "sk-live-test" not in r.stdout          # 密钥不回显
    finally:
        srv.shutdown()
        srv.server_close()

def test_dev_verify_env_accepts_map_override_and_normalizes_models_url():
    """Mac mini dev 也能用官方 MAP 做云模型 mimic：DEV_MODEL_API 写 base 即可。"""
    seen = {"path": None, "auth": None}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization")
            body = json.dumps({"data": [{"id": "MiniCPM-V-4.7-1B"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # 云模型 mimic 显式覆盖：退出默认全 mimic 守卫（否则 audit 会按本机 :8081 判 FAIL）
        env = dict(os.environ, KITCHEN_ENV="dev", KITCHEN_DEV_MIMIC="0",
                   DEV_MODEL_API=f"http://127.0.0.1:{port}/v1",
                   DEV_MODEL="MiniCPM-V-4.7-1B", MAP_API_KEY="sk-dev-test")
        r = subprocess.run([sys.executable, "scripts/verify_env.py", "dev"],
                           cwd=ROOT, env=env, capture_output=True, text=True,
                           timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "本地模型端点可达" in r.stdout and "PASS" in r.stdout
        assert seen["path"] == "/v1/models"
        assert "sk-dev-test" not in r.stdout
    finally:
        srv.shutdown()
        srv.server_close()
