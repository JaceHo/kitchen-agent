#!/usr/bin/env python3
"""局域网本地 MiniCPM-V 桥：把 Mac 上 llama.cpp（默认 127.0.0.1:8081）暴露给同 LAN 板端。

背景：板端内存 447Mi 不能硬塞 MiniCPM-V Q4；但“本地模型贡献”可用
「Mac/PC 跑 llama.cpp 本地 MiniCPM-V + 松果CAM 采集/显示/语音 + 状态机/证据链」证明，
不依赖 MAP 云 API。此桥只转发 TCP（无状态、无日志正文、不保存图片/密钥）。

用法：
  python3 scripts/lan_local_vlm.py check                 # 打印本机 LAN IP + 本地 /models 状态
  python3 scripts/lan_local_vlm.py serve --port 18081    # 后台常驻（Ctrl-C 停）
板端：
  KITCHEN_ENV=qa MAP_API_BASE=http://<mac-lan-ip>:18081/v1 \
    MAP_MODEL=MiniCPM-V-4_7-1B-Q4_K_M.gguf python3 scripts/board_run.py ...
注意：仅绑定受信任家庭/实验室局域网；不要把端口映射到公网。
"""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import threading
import urllib.request


def _lan_ip() -> str:
    try:
        out = subprocess.check_output(["ipconfig", "getifaddr", "en0"],
                                      text=True, timeout=2).strip()
        if out:
            return out
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.31.1", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "<mac-lan-ip>"


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except Exception:
            pass


def _handle(client: socket.socket, target: tuple[str, int]) -> None:
    try:
        upstream = socket.create_connection(target, timeout=10)
    except Exception:
        client.close()
        return
    threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
    threading.Thread(target=_pipe, args=(upstream, client), daemon=True).start()


def serve(host: str, port: int, target_host: str, target_port: int) -> int:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(64)
    print(f"[lan-local-vlm] {host}:{port} -> {target_host}:{target_port} "
          f"(LAN {_lan_ip()}:{port})", flush=True)
    try:
        while True:
            client, _ = srv.accept()
            threading.Thread(target=_handle, args=(client, (target_host, target_port)),
                             daemon=True).start()
    except KeyboardInterrupt:
        return 0
    finally:
        srv.close()


def check(port: int) -> int:
    ip = _lan_ip()
    url = f"http://127.0.0.1:{port}/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=4) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
        ids = [m.get("id") for m in body.get("data", []) if isinstance(m, dict)]
        print(json.dumps({"lan_ip": ip, "local_models_url": url,
                          "ok": bool(ids), "models": ids}, ensure_ascii=False))
        return 0 if ids else 1
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"lan_ip": ip, "local_models_url": url,
                          "ok": False, "error": f"{type(e).__name__}: {e}"},
                         ensure_ascii=False))
        return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="LAN local MiniCPM-V bridge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ps = sub.add_parser("serve")
    ps.add_argument("--host", default="0.0.0.0")
    ps.add_argument("--port", type=int, default=18081)
    ps.add_argument("--target-host", default="127.0.0.1")
    ps.add_argument("--target-port", type=int, default=8081)
    pc = sub.add_parser("check")
    pc.add_argument("--port", type=int, default=8081)
    args = ap.parse_args(argv)
    if args.cmd == "check":
        return check(args.port)
    return serve(args.host, args.port, args.target_host, args.target_port)


if __name__ == "__main__":
    raise SystemExit(main())