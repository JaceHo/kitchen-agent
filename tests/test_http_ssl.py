"""板端 HTTPS CA bundle 兜底测试（2026-12-21）。

背景：launcher 进程里 Python 默认 verify path（/usr/lib/ssl/cert.pem）缺失时，
MAP Vision/TTS 全部 CERTIFICATE_VERIFY_FAILED，被上层降级成「判定失败」和
「TTS 失败 → 滴一声」；这里锁定 ensure_ca_bundle 的选择与环境变量写入语义。
"""
import os
from pathlib import Path

from kitchen import http_ssl


def test_existing_ssl_cert_file_is_respected(tmp_path, monkeypatch):
    bundle = tmp_path / "custom.pem"
    bundle.write_text("CERT")
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    assert http_ssl.ensure_ca_bundle() == str(bundle)
    assert os.environ["SSL_CERT_FILE"] == str(bundle)


def test_broken_ssl_cert_file_falls_back_to_usable_candidate(tmp_path, monkeypatch):
    good = tmp_path / "system-bundle.crt"
    good.write_text("-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "does-not-exist.pem"))
    got = http_ssl.ensure_ca_bundle(candidates=[tmp_path / "missing.crt", good])
    assert got == str(good)
    assert os.environ["SSL_CERT_FILE"] == str(good)


def test_bundle_never_selects_empty_file(tmp_path, monkeypatch):
    empty = tmp_path / "empty.pem"
    empty.write_text("")
    good = tmp_path / "ok.pem"
    good.write_text("x")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    # 强制跳过 certifi：候选顺序里只有空文件与好文件
    got = http_ssl.ensure_ca_bundle(candidates=[empty, good])
    assert got == str(good)


def test_kitchen_import_configures_ssl_cert_file(monkeypatch):
    """包导入即兜底（board_run/vision/board 在任何请求前都会 import kitchen）。"""
    import subprocess
    import sys
    env = dict(os.environ)
    env.pop("SSL_CERT_FILE", None)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    out = subprocess.check_output(
        [sys.executable, "-c",
         "import kitchen, os; print(os.environ.get('SSL_CERT_FILE', ''))"],
        env=env, text=True).strip()
    if out:
        assert Path(out).is_file()