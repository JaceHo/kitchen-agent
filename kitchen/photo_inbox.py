#!/usr/bin/env python3
"""手机补拍上传收件箱 —— 设备主动请求手机补图（厨师端空状态「手机补图」按钮）。

职责边界（与 PITCH §3.1 三触点对齐，2026-12-20 落地）：
- ① 采集补位：手机竖拍冰箱内腔 → POST 图片到收件箱 → collect() 交给
  cooking.inventory_from_photos 多帧合并（本文件只管「收 + 验 + 去重 + 交」）；
- 触发方式是「设备主动请求」：request() 写结构化上传请求事件，手机端/推送
  通道读它去拍照；这是常驻设备相对手机 App 的真正增量；
- 板上与 dev 同构：dev 用 serve() 的本地 HTTP 端点；板上走 CPM Harness 工具
  把图片写进同一个 inbox 目录（文件名/校验规则不变），上层逻辑零改动。

诚实口径：
- 默认只绑 127.0.0.1；--lan 才对外网卡，且只在可信局域网使用；不做鉴权，
  不承载健康/身份敏感数据，画面仅在本地盘符间流转，不出公网；
- 坏图/超限/目录穿越一律拒绝，不落盘；消费按内容 SHA-256 幂等，
  同一张照片重复上传不会被重复送模型；
- 上传请求、到达、消费都落结构化 JSONL，可复核（不是伪造的「已上传」）。
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

from PIL import Image

from . import camera

DEFAULT_PORT = 8765
MAX_BYTES = 12_000_000          # 12MB 上限，手机原图足够，挡住异常大包
VALID_SUFFIX = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_REQ_SEQ = itertools.count(1)   # 同毫秒多次「手机补图」请求也要有不同 id

# 失败原因 → 手机可读中文（手机页显示 reason 给排障，同时给这句人话）
REASON_ZH = {
    "empty": "照片是空的，请重新拍一张再传",
    "too_large": "照片太大（超过 12MB），换张小点的或压缩后再传",
    "bad_image": "这张图打不开，确认是 JPG/PNG 格式，再重拍一张",
    "bad_request": "上传请求格式不对，请刷新页面重试",
    "not_found": "上传地址不对，请重新打开页面",
    "no_file": "还没选照片，先点「选择文件」或拍一张",
}

# 手机上传页：GET / 打开，选图/拍照后 raw POST 到既有 /upload（验图去重逻辑不变）。
# 无外部依赖、无鉴权（仅可信局域网 / --lan），不承载敏感数据。
UPLOAD_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>补拍上传</title><style>
body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:20px;background:#f5f6f8;color:#18181b}
h1{font-size:19px;margin:0 0 8px}p{font-size:13px;line-height:1.6;color:#52525b;margin:0 0 16px}
.card{background:#fff;border:1px solid #e4e4e7;border-radius:12px;padding:18px;margin-bottom:14px}
input[type=file]{width:100%;font-size:13px;padding:12px;border:1px dashed #a1a1aa;border-radius:8px}
button{width:100%;min-height:50px;font-size:16px;border:0;border-radius:10px;background:#2563eb;color:#fff;margin-top:14px}
button:disabled{background:#a1a1aa}
#msg{font-size:14px;margin-top:12px;min-height:20px}.ok{color:#15803d}.err{color:#b91c1c}
code{font-size:12px;background:#f4f4f5;padding:2px 5px;border-radius:4px}
</style></head><body>
<h1>补拍上传</h1>
<p>拍冰箱或橱柜内腔，传回板子拼进盘点。仅在同一可信局域网内使用。</p>
<div class="card">
<input id="f" type="file" accept="image/*" capture="environment">
<button id="b" onclick="up()">上传照片</button>
<div id="msg"></div>
</div>
<div class="card"><p style="margin:0">收件箱：<span id="st">读取中…</span></p>
<p style="margin:8px 0 0" id="ev">事件读取中…</p></div>
<div class="card"><p style="margin:0 0 10px">历史回看（只读 · 最近 30 张）</p>
<div id="hist"><p style="color:#71717a">加载中…</p></div></div>
<script>
var TOKEN="__TOKEN__";
function H(){return TOKEN?{'X-Token':TOKEN}:{}}
function F(p){return fetch(p,{headers:H()})}
function show(t,c){var m=document.getElementById('msg');m.textContent=t;m.className=c||''}
function loadStatus(){
F('/status').then(function(r){return r.json()}).then(function(j){
document.getElementById('st').textContent='待收 '+j.pending+' / 已用 '+j.consumed+' 张';
document.getElementById('ev').textContent='请求 '+j.upload_requests+' · 收到 '+j.received+
' · 重复 '+j.duplicates+' · 拒绝 '+j.rejected+' · 合并 '+j.merged
}).catch(function(){document.getElementById('st').textContent='状态读取失败'})
}
function loadHistory(){
F('/history').then(function(r){return r.json()}).then(function(j){
var h=document.getElementById('hist');
if(!j.rows.length){h.innerHTML='<p style="color:#71717a">还没有已消费的照片</p>';return}
h.innerHTML=j.rows.map(function(x){
var t=x.ts?new Date(x.ts*1000).toLocaleString('zh-CN'):'';
var pq=TOKEN?('?token='+encodeURIComponent(TOKEN)):'';
var img=x.photo?'<img src="/photo/'+encodeURIComponent(x.photo)+pq+'" style="width:64px;height:64px;object-fit:cover;border-radius:6px">':'<div style="width:64px;height:64px;background:#e4e4e7;border-radius:6px"></div>';
return '<div style="display:flex;gap:10px;align-items:center;padding:6px 0;border-top:1px solid #f4f4f5">'+img+'<div style="font-size:12px;color:#52525b;word-break:break-all">'+t+'<br>'+x.name+'</div></div>'
}).join('')
}).catch(function(){document.getElementById('hist').textContent='历史读取失败'})
}
loadStatus();loadHistory();
async function up(){
var f=document.getElementById('f').files[0];
if(!f){show('先选一张照片','err');return}
var b=document.getElementById('b');b.disabled=true;show('上传中…','');
try{
var buf=await f.arrayBuffer();
var hdr=Object.assign({'Content-Type':f.type||'application/octet-stream'},H());
var r=await fetch('/upload?name='+encodeURIComponent(f.name||'fridge.jpg'),
{method:'POST',headers:hdr,body:buf});
var j=await r.json();
if(j.ok){show(j.duplicate?'同一张已收到，回板子点「收补图」':'上传成功，回板子点「收补图」','ok');loadStatus();loadHistory()}
else{show('上传失败：'+(j.message||j.reason||'未知'),'err')}
}catch(e){show('上传出错：'+e,'err')}finally{b.disabled=false}
}
</script></body></html>"""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_name(name: str) -> str:
    """只取 basename，挡目录穿越；空/非法后缀回退为 upload。"""
    base = os.path.basename(str(name or "")).strip()
    base = "".join(ch for ch in base if ch not in ("/", "\\", "\x00"))[:120]
    stem, dot, ext = base.rpartition(".")
    if not dot or "." + ext.lower() not in VALID_SUFFIX:
        return (base[:100] or "upload") + ".jpg"
    return stem[:100] + "." + ext.lower()


def _append_jsonl(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
    with path.open("a+b") as f:
        # 上次写入若被断电截成半行（没有换行），直接 append 会把新记录粘在
        # 坏行尾巴上一起丢失；先补一个换行，让新事件独立成行。
        f.seek(0, os.SEEK_END)
        if f.tell() > 0:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.write(line)


def _read_dicts(path: Path) -> list[dict]:
    """逐行读 JSONL，坏行/半行/非法 UTF-8/非 dict 标量一律跳过不抛。

    断电半行、旧版本写入 null、手工编辑错误都曾让 receive/status/history
    整条链路 AttributeError/UnicodeDecodeError 永久崩掉；账本读取必须 fail-open。
    """
    if not path.exists():
        return []
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    out: list[dict] = []
    for bline in raw.splitlines():
        if not bline.strip():
            continue
        try:
            rec = json.loads(bline.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError):
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _safe_limit(limit, default: int = 30) -> int:
    if isinstance(limit, bool):
        return default
    try:
        n = int(limit)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, min(n, 200))


def _safe_max_bytes(raw) -> int:
    if isinstance(raw, bool):
        return MAX_BYTES
    try:
        n = int(raw)
    except (TypeError, ValueError, OverflowError):
        return MAX_BYTES
    return n if n > 0 else MAX_BYTES


def _safe_ts(raw) -> float | None:
    if isinstance(raw, bool):
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


class PhotoInbox:
    """本地收件箱：receive() 落图 → collect() 验权消费 → 交上层合并。"""

    def __init__(self, root: str | Path, *, max_bytes: int = MAX_BYTES,
                 token: str = ""):
        self.root = Path(root)
        self.inbox_dir = self.root / "inbox"
        self.consumed_path = self.root / "consumed.jsonl"
        self.events_path = self.root / "photo_events.jsonl"
        self.max_bytes = _safe_max_bytes(max_bytes)
        self.token = str(token or "")  # 非空则所有 HTTP 端点要求 X-Token 匹配
        # 手机端同图并发上传/边传边收：查重 + 落盘 + 消费必须串行，否则多个
        # 线程同时通过 _pending_hashes() 检查会把同一张图写成多份待收。
        self._lock = threading.RLock()
        self.inbox_dir.mkdir(parents=True, exist_ok=True)

    def _consumed(self) -> set[str]:
        out: set[str] = set()
        for rec in _read_dicts(self.consumed_path):
            h = rec.get("sha256")
            if isinstance(h, str) and h.strip():
                out.add(h.strip())
        return out

    def _pending_hashes(self) -> set[str]:
        """收件箱里已经落盘但还没消费的图，按内容哈希去重（探针：同图换名重复上传）。"""
        out: set[str] = set()
        for p in self.inbox_dir.glob("*"):
            if not p.is_file() or p.suffix.lower() not in VALID_SUFFIX:
                continue
            try:
                out.add(_sha(p.read_bytes()))
            except OSError:
                continue
        return out

    def request(self, reason: str, *, dishes: Iterable[str] | None = None) -> dict:
        """设备主动请求补拍：写结构化事件，返回带 id 的请求（手机端据此拍照上传）。"""
        if isinstance(dishes, str):
            raw_dishes = [dishes]
        elif isinstance(dishes, (list, tuple, set)):
            raw_dishes = list(dishes)
        else:
            raw_dishes = []
        suggested = []
        for x in raw_dishes:
            if isinstance(x, str) and x.strip():
                s = x.strip()
                if s not in suggested:
                    suggested.append(s)
        rec = {
            "ts": round(time.time(), 3),
            "kind": "upload_request",
            "id": f"req_{int(time.time() * 1000)}_{os.getpid()}_{next(_REQ_SEQ)}",
            "reason": str(reason or "")[:160],
            "target": "fridge_or_counter",
            "suggested_dishes": suggested[:4],
            "upload_hint": "POST JPEG/PNG to /upload?name=fridge.jpg",
        }
        _append_jsonl(self.events_path, rec)
        return rec

    def receive(self, data: bytes, name: str = "upload.jpg") -> dict:
        """收一张图（线程安全）：验大小 → 验可解码 → 验后缀 → 按内容哈希去重落盘。"""
        with self._lock:
            return self._receive_locked(data, name)

    def _receive_locked(self, data: bytes, name: str = "upload.jpg") -> dict:
        if not isinstance(data, (bytes, bytearray)) or not data:
            return self._reject(name, "empty", "空数据")
        if len(data) > self.max_bytes:
            return self._reject(name, "too_large", f"超过 {self.max_bytes} 字节")
        safe = _safe_name(name)
        try:
            with Image.open(__import__("io").BytesIO(bytes(data))) as im:
                im.verify()
        except Exception as e:  # noqa: BLE001 — 坏图必须显式拒绝，不落盘
            return self._reject(safe, "bad_image", type(e).__name__)
        h = _sha(bytes(data))
        if h in self._consumed() or h in self._pending_hashes():
            _append_jsonl(self.events_path, {
                "ts": round(time.time(), 3), "kind": "upload_duplicate",
                "sha256": h, "name": safe,
            })
            return {"ok": True, "duplicate": True, "sha256": h, "path": None}
        out = self.inbox_dir / f"{h[:16]}_{safe}"
        tmp = out.with_name(out.name + f".{os.getpid()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, out)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        _append_jsonl(self.events_path, {
            "ts": round(time.time(), 3), "kind": "upload_received",
            "sha256": h, "name": safe, "bytes": len(data),
        })
        return {"ok": True, "duplicate": False, "sha256": h,
                "path": str(out), "bytes": len(data)}

    def _reject(self, name: str, reason: str, detail: str) -> dict:
        _append_jsonl(self.events_path, {
            "ts": round(time.time(), 3), "kind": "upload_rejected",
            "name": str(name)[:120], "reason": reason, "detail": detail[:120],
        })
        return {"ok": False, "reason": reason, "detail": detail,
                "message": REASON_ZH.get(reason, "上传失败，请重试")}

    def collect(self, *, prepare: bool = True) -> list[str]:
        """返回本轮新到且未消费的图片路径；已消费的按内容哈希跳过（幂等）。

        prepare=True 时统一过 camera.prepare_frame（EXIF 竖拍旋正 + ≤800px
        压缩 + 内容哈希缓存），与固定机位帧、dev 夹具图走同一入口。
        与 receive() 共用锁：边传边收时不会把正在落盘的图漏掉或重复消费。
        """
        with self._lock:
            return self._collect_locked(prepare=prepare)

    def _collect_locked(self, *, prepare: bool = True) -> list[str]:
        seen = self._consumed()
        fresh: list[tuple[str, Path]] = []
        for p in sorted(self.inbox_dir.glob("*")):
            if not p.is_file() or p.suffix.lower() not in VALID_SUFFIX:
                continue
            try:
                h = _sha(p.read_bytes())
            except OSError:
                continue
            if h in seen:
                continue
            # 同内容多文件（并发上传/人工拷贝/旧版本残留）在同一轮只送审一次：
            # 记入 seen 后第二个同哈希文件跳过，不重复调模型、不重复记 consumed。
            seen.add(h)
            fresh.append((h, p))
        out: list[str] = []
        for h, p in fresh:
            try:
                path = camera.prepare_frame(p) if prepare else str(p)
            except Exception:  # noqa: BLE001 — 单帧坏图不阻断其余帧
                _append_jsonl(self.events_path, {
                    "ts": round(time.time(), 3), "kind": "upload_prepare_failed",
                    "sha256": h, "name": p.name,
                })
                continue
            out.append(path)
            _append_jsonl(self.consumed_path, {
                "ts": round(time.time(), 3), "sha256": h, "name": p.name,
            })
            _append_jsonl(self.events_path, {
                "ts": round(time.time(), 3), "kind": "upload_consumed",
                "sha256": h, "name": p.name, "prepared": path,
            })
        return out

    def stats(self) -> dict:
        return {
            "pending": len([p for p in self.inbox_dir.glob("*")
                            if p.is_file() and p.suffix.lower() in VALID_SUFFIX]),
            "consumed": len(self._consumed()),
            "root": str(self.root),
        }

    def _events(self) -> list[dict]:
        return _read_dicts(self.events_path)

    def status(self) -> dict:
        """只读状态：待收/已消费 + 事件计数（手机/网页状态面用）。"""
        ev = self._events()

        def count(kind: str) -> int:
            return sum(1 for e in ev if e.get("kind") == kind)

        ts_vals = [v for v in (_safe_ts(e.get("ts")) for e in ev)
                   if v is not None]
        return {
            **self.stats(),
            "upload_requests": count("upload_request"),
            "received": count("upload_received"),
            "duplicates": count("upload_duplicate"),
            "rejected": count("upload_rejected"),
            "merged": count("upload_consumed"),
            "last_event_ts": max(ts_vals, default=0.0),
        }

    def history(self, limit: int = 30) -> list[dict]:
        """只读回看：最近消费的图片（时间/哈希/可访问文件名），缩略图走 /photo。"""
        rows = []
        for rec in _read_dicts(self.consumed_path):
            h = rec.get("sha256")
            h = h.strip() if isinstance(h, str) else ""
            stored = str(rec.get("name", "") or "")  # 落盘时的实际文件名（已含 hash 前缀）
            # 兼容两种账本：新账 name 即 inbox 文件名；旧账可能只有原始名，回退拼前缀
            cand = stored if (stored and (self.inbox_dir / stored).is_file()) else (
                f"{h[:16]}_{stored}" if h and stored
                and (self.inbox_dir / f"{h[:16]}_{stored}").is_file() else "")
            rows.append({"ts": rec.get("ts"), "sha256": h, "name": stored, "photo": cand})
        return rows[::-1][:_safe_limit(limit)]

    # ------------------------------------------------------------ dev HTTP 端点
    def handler(self):
        """返回 BaseHTTPRequestHandler 子类；服务 GET /（手机上传页）、GET /health、POST /upload。"""
        inbox = self

        class _Handler(__import__("http.server", fromlist=["BaseHTTPRequestHandler"])
                       .BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):  # 安静日志，避免刷屏
                pass

            def _json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _html(self, body: str) -> None:
                raw = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _authorized(self) -> bool:
                if not inbox.token:
                    return True
                # header 或 URL ?token= 二选一（手机页面把 token 带在 URL 里）
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query)
                supplied = (self.headers.get("X-Token")
                            or (q.get("token") or [""])[0])
                return supplied == inbox.token

            def do_GET(self):  # noqa: N802
                if not self._authorized():
                    self._json(401, {"ok": False, "reason": "unauthorized",
                                     "message": "口令不对，请重新打开带口令的链接"})
                    return
                path = self.path.split("?", 1)[0]
                if path == "/health":
                    self._json(200, {"ok": True, **inbox.stats()})
                elif path in ("/", "/upload"):
                    self._html(UPLOAD_PAGE.replace("__TOKEN__", inbox.token))
                elif path == "/status":
                    self._json(200, {"ok": True, **inbox.status()})
                elif path == "/history":
                    self._json(200, {"ok": True, "rows": inbox.history()})
                elif path.startswith("/photo/"):
                    # 只读缩略图：文件名来自本服务落盘账本，只做 basename 穿越防护，
                    # 不能再跑 _safe_name（会给 fridge.png.jpg 二次补 .jpg）
                    raw_name = path[len("/photo/"):].split("?", 1)[0]
                    name = os.path.basename(raw_name.replace("\\", "/"))
                    f = inbox.inbox_dir / name
                    if (not name or name in (".", "..") or not f.is_file()
                            or f.suffix.lower() not in VALID_SUFFIX):
                        self._json(404, {"ok": False, "reason": "not_found"})
                        return
                    raw = f.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self._json(404, {"ok": False, "reason": "not_found"})

            def do_POST(self):  # noqa: N802
                if not self._authorized():
                    self._json(401, {"ok": False, "reason": "unauthorized",
                                     "message": "口令不对，请重新打开带口令的链接"})
                    return
                if self.path.split("?", 1)[0] != "/upload":
                    self._json(404, {"ok": False, "reason": "not_found"})
                    return
                try:
                    from urllib.parse import parse_qs, urlparse
                    q = parse_qs(urlparse(self.path).query)
                    name = (q.get("name") or [self.headers.get("X-File-Name", "upload.jpg")])[0]
                    length = int(self.headers.get("Content-Length", "0"))
                except (ValueError, TypeError):
                    self._json(400, {"ok": False, "reason": "bad_request"})
                    return
                if length <= 0:
                    self._json(400, {"ok": False, "reason": "empty",
                                     "message": REASON_ZH["empty"]})
                    return
                if length > inbox.max_bytes:
                    # 先把大包读完再回 413，否则客户端还在写 → 收到 broken pipe，
                    # 连错误提示都拿不到（实测缺陷，2026-12-20）
                    self.rfile.read(length)
                    self._json(413, {"ok": False, "reason": "too_large",
                                     "message": REASON_ZH["too_large"]})
                    return
                data = self.rfile.read(length)
                result = inbox.receive(data, name)
                self._json(200 if result.get("ok") else 400, result)

        return _Handler

    def serve(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> None:
        """dev/本机上传端点；板上不走这里（见模块 docstring）。"""
        make_http_server(self, host=host, port=port).serve_forever()


def make_http_server(inbox: PhotoInbox, *, host: str = "127.0.0.1",
                     port: int = DEFAULT_PORT):
    """构造收件箱 HTTP 服务：加大 listen backlog，避免手机多标签并发上传时
    socketserver 默认 backlog=5 被占满 → 新连接在客户端写入阶段 broken pipe。"""
    from http.server import ThreadingHTTPServer

    class _InboxHTTPServer(ThreadingHTTPServer):
        request_queue_size = 64
        daemon_threads = True

    return _InboxHTTPServer((host, int(port)), inbox.handler())


def merge_uploads(inbox: PhotoInbox, base_ingredients: list[str], *,
                  recognize=None, api: str | None = None,
                  model: str | None = None) -> dict:
    """收件箱新图 + 现有盘点结果 → 合并后的完整清单（上层直接拿去推荐）。

    只消费「本轮新到」的照片；失败帧按 inventory_from_photos 的 failed 账上交，
    不伪造食材。返回 {ingredients, added, recognized, sources, failed}；
    `recognized` 是这批补拍图认出的食材（含已存在的），供 UI 给这些条目
    补上「手机」来源并区分「新拍到的 / 收件箱为空 / 图没看清」。
    """
    from .cooking import inventory_from_photos, merge_inventory
    if isinstance(base_ingredients, str):
        raw_before = [base_ingredients]
    elif isinstance(base_ingredients, (list, tuple, set)):
        raw_before = list(base_ingredients)
    else:
        raw_before = []
    before = merge_inventory([x for x in raw_before if isinstance(x, str)])
    paths = inbox.collect()
    if not paths:
        return {"ingredients": before, "added": 0,
                "recognized": [], "sources": 0, "failed": 0}
    res = inventory_from_photos(paths, recognize=recognize, api=api, model=model)
    got = res.get("ingredients", [])
    merged = merge_inventory(before, got)
    # before 已按标准名归一：用户原盘点是「番茄」、手机补拍认出「西红柿」时
    # 两者是同一食材，不能因为原始别名不同把 added 误报成 +1。
    added = len([x for x in merged if x not in before])
    return {"ingredients": merged, "added": added, "recognized": list(got),
            "sources": res.get("sources", len(paths)),
            "failed": res.get("failed", 0)}


def _selftest() -> int:
    import io
    with tempfile.TemporaryDirectory() as td:
        box = PhotoInbox(td)
        ok = True

        def _png(color) -> bytes:
            buf = io.BytesIO()
            Image.new("RGB", (20, 20), color).save(buf, format="PNG")
            return buf.getvalue()

        img = _png((120, 60, 30))
        req = box.request("识别到 1 样，冰箱内腔待补拍", dishes=["西红柿炒鸡蛋"])
        ok &= req.get("kind") == "upload_request" and bool(req.get("id"))
        r1 = box.receive(img, "fridge.png")
        ok &= bool(r1.get("ok")) and r1.get("duplicate") is False
        r2 = box.receive(img, "fridge.png")            # 同图同名 → 重复
        ok &= bool(r2.get("duplicate"))
        r3 = box.receive(_png((30, 120, 60)), "counter.jpg")  # 不同图 → 收
        ok &= bool(r3.get("ok")) and r3.get("duplicate") is False
        bad = box.receive(b"not-an-image", "bad.jpg")
        ok &= bad.get("ok") is False and bad.get("reason") == "bad_image"
        # 越界文件名被收敛到 basename（用第三张不同图避免被判重复）
        trav = box.receive(_png((60, 30, 120)), "../../etc/passwd")
        trav_name = Path(str(trav.get("path", "upload.jpg"))).name
        ok &= trav.get("ok") is True and "passwd" in trav_name \
            and trav_name.endswith(".jpg") and ".." not in trav_name
        paths = box.collect()
        ok &= len(paths) == 3 and all(Path(p).exists() for p in paths)
        ok &= len(box.collect()) == 0  # 幂等：再收一次没有新图
        stats = box.stats()
        ok &= stats["consumed"] == 3 and stats["pending"] == 3
        print("selftest", "OK" if ok else "FAIL", stats)
        return 0 if ok else 1


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="松果CAM 手机补拍收件箱")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--root", default="", help="收件箱根目录")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--lan", action="store_true", help="监听所有网卡（仅可信局域网）")
    ap.add_argument("--token", default="", help="访问口令；--lan 对外时强烈建议设置")
    args = ap.parse_args()
    if args.selftest:
        raise SystemExit(_selftest())
    if not args.root:
        raise SystemExit("需要 --root（或 --selftest）")
    host = "0.0.0.0" if args.lan else args.host
    if args.lan and not args.token:
        print("[photo_inbox] 警告：--lan 对外但没设 --token，同网段任何人都能传图/看历史；"
              "建议加 --token <口令>")
    url_hint = f"?token={args.token}" if args.token else ""
    print(f"[photo_inbox] 监听 {host}:{args.port} → {args.root}")
    print(f"[photo_inbox] 手机打开：http://<本机IP>:{args.port}/{url_hint}")
    PhotoInbox(args.root, token=args.token).serve(host=host, port=args.port)
