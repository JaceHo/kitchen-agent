#!/usr/bin/env python3
"""从 audit.jsonl 生成厨房复盘审计报告（Markdown 或单文件 HTML）。

用法：
  python3 scripts/audit_report.py --audit data/audit.jsonl
  python3 scripts/audit_report.py --audit data/audit.jsonl --out data/audit_report.md
  python3 scripts/audit_report.py --audit data/audit.jsonl --out data/audit_report.html --limit 50

报告内容：
- 概览：总条数、巡检/食材池/选菜/做菜计数、哈希链状态、照片完整性状态；
- 时间线：每条事件的时间、类型、标题、摘要、证据照片、元数据；
- HTML 为单文件自包含（照片内嵌 base64），可直接发到手机/电脑浏览器查看；
- 若审计链断裂、照片缺失或哈希不一致，报告顶部明确告警，CLI 返回非零。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen.user_text import friendly_patrol_summary  # noqa: E402

KIND_ORDER = ("patrol", "pool", "select", "cook")
KIND_COLORS = {
    "patrol": "#6eb4ff",
    "pool": "#29ae98",
    "select": "#ffbe3c",
    "cook": "#ff965a",
}


def _fmt_ts(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "-"


def _scalar_meta(entry: dict) -> list[tuple[str, str]]:
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    rows: list[tuple[str, str]] = []
    for key, val in meta.items():
        if isinstance(val, (str, int, float, bool)) or val is None:
            text = str(val)
            if len(text) > 120:
                text = text[:117] + "…"
            rows.append((str(key), text))
    return rows


def _photo_status(entry: dict, audit_path: Path) -> tuple[Path | None, str, str]:
    """返回 (照片路径或 None, 状态 ok/missing/mismatch/none, 提示文案)。"""
    rel = str(entry.get("photo") or "")
    declared = str(entry.get("photo_sha256") or "")
    if not rel and not declared:
        return None, "none", "无照片"
    p = audit_mod.entry_photo_path(entry, audit_path)
    if p is None:
        return None, "missing", "照片缺失"
    if declared:
        try:
            actual = audit_mod._sha_bytes(p.read_bytes())
        except OSError:
            return None, "missing", "照片不可读"
        if actual != declared:
            return p, "mismatch", "照片哈希不一致"
    return p, "ok", ""


def _issues_by_line(photos: dict) -> dict[int, str]:
    out: dict[int, str] = {}
    for it in (photos or {}).get("issues") or []:
        try:
            out[int(it.get("line"))] = str(it.get("reason") or "")
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def _photo_from_issues(entry: dict, audit_path: Path, line_no: int,
                       issues: dict[int, str]) -> tuple[Path | None, str, str]:
    """复用 verify_photos 的结果给出照片状态，避免导出时逐张重复读+哈希。"""
    rel = str(entry.get("photo") or "")
    declared = str(entry.get("photo_sha256") or "")
    if not rel and not declared:
        return None, "none", "无照片"
    reason = issues.get(int(line_no), "")
    if reason in ("missing", "unreadable"):
        return None, "missing", ("照片缺失" if reason == "missing" else "照片不可读")
    p = audit_mod.entry_photo_path(entry, audit_path)
    if p is None:
        return None, "missing", "照片缺失"
    if reason == "hash_mismatch":
        return p, "mismatch", "照片哈希不一致"
    return p, "ok", ""


def build_markdown(audit_path: str | Path, *, limit: int = 0,
                   title: str = "厨房复盘审计报告",
                   entries: list[dict] | None = None,
                   chain: dict | None = None,
                   photos: dict | None = None) -> tuple[str, dict]:
    audit_path = Path(audit_path)
    entries = audit_mod.read_audit(audit_path) if entries is None else list(entries)
    chain = audit_mod.verify_audit_chain(audit_path) if chain is None else dict(chain)
    photos = audit_mod.verify_photos(audit_path, entries) if photos is None else dict(photos)
    summary = audit_mod.summarize(entries)
    total = len(entries)
    shown_pairs = list(enumerate(entries, 1))[::-1]
    if limit and limit > 0:
        shown_pairs = shown_pairs[:limit]
    issues = _issues_by_line(photos)
    lines: list[str] = [f"# {title}", ""]
    lines.append(f"- 数据源：`{audit_path}`")
    lines.append(f"- 生成时间：{_fmt_ts(time.time())}")
    lines.append(f"- 事件总数：{total}（巡检 {summary['counts']['patrol']} · "
                 f"食材池 {summary['counts']['pool']} · 选菜 {summary['counts']['select']} · "
                 f"做菜 {summary['counts']['cook']}）")
    if chain.get("ok"):
        lines.append(f"- 哈希链：✅ OK（{chain.get('count', total)} 条）")
    else:
        lines.append(f"- 哈希链：❌ 断裂于第 {chain.get('broken_at')} 条"
                     f"（{chain.get('reason')}）")
    if photos.get("ok"):
        lines.append(f"- 照片证据：✅ {photos.get('ok_count', 0)}/{photos.get('total', 0)} 通过校验")
    else:
        lines.append(f"- 照片证据：❌ 缺失 {photos.get('missing', 0)} · "
                     f"哈希不一致 {photos.get('mismatch', 0)}")
    lines.append("")
    if not shown_pairs:
        lines.append("_还没有复盘记录：完成一次巡检或做菜后重新生成。_")
        return "\n".join(lines) + "\n", {"chain": chain, "photos": photos,
                                         "summary": summary}

    lines.append("## 时间线（最新在前）")
    lines.append("")
    for i, (line_no, e) in enumerate(shown_pairs, 1):
        kind = str(e.get("kind") or "patrol")
        klabel = audit_mod.KIND_LABELS.get(kind, kind)
        title = friendly_patrol_summary(
            e.get('title') or e.get('action') or '事件', fallback='事件')
        lines.append(f"### {i}. {_fmt_ts(e.get('ts'))} · [{klabel}] {title}")
        lines.append("")
        summary = friendly_patrol_summary(e.get("summary") or "")
        if summary:
            lines.append(summary)
            lines.append("")
        photo_path, status, note = _photo_from_issues(e, audit_path, line_no, issues)
        rel = str(e.get("photo") or "")
        if photo_path is not None:
            lines.append(f"![{klabel}证据]({rel})")
            if status != "ok":
                lines.append("")
                lines.append(f"> ⚠️ {note}")
            lines.append("")
        else:
            lines.append(f"> {note}")
            lines.append("")
        for key, val in _scalar_meta(e):
            lines.append(f"- **{key}**: {val}")
        meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
        leftover = {k: v for k, v in meta.items()
                    if not (isinstance(v, (str, int, float, bool)) or v is None)}
        if leftover:
            lines.append("- **详情**:")
            lines.append("")
            lines.append("```json")
            lines.append(json.dumps(leftover, ensure_ascii=False, indent=2))
            lines.append("```")
        lines.append("")
    return "\n".join(lines) + "\n", {"chain": chain, "photos": photos,
                                     "summary": summary}


def _data_uri_from_bytes(suffix: str, data: bytes) -> str:
    suffix = suffix.lower()
    mime = {".png": "image/png", ".webp": "image/webp", ".bmp": "image/bmp"}.get(
        suffix, "image/jpeg")
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _img_data_uri(photo_path: Path) -> str:
    return _data_uri_from_bytes(photo_path.suffix, photo_path.read_bytes())


def build_html(audit_path: str | Path, *, limit: int = 0,
               title: str = "厨房复盘审计报告",
               entries: list[dict] | None = None,
               chain: dict | None = None,
               photos: dict | None = None) -> tuple[str, dict]:
    audit_path = Path(audit_path)
    entries = audit_mod.read_audit(audit_path) if entries is None else list(entries)
    chain = audit_mod.verify_audit_chain(audit_path) if chain is None else dict(chain)
    photos = audit_mod.verify_photos(audit_path, entries) if photos is None else dict(photos)
    summary = audit_mod.summarize(entries)
    total = len(entries)
    shown_pairs = list(enumerate(entries, 1))[::-1]
    if limit and limit > 0:
        shown_pairs = shown_pairs[:limit]
    issues = _issues_by_line(photos)
    esc = html.escape

    def badge(text: str, color: str) -> str:
        return (f'<span class="badge" style="--c:{color}">'
                f'<i></i>{esc(text)}</span>')

    cards: list[str] = []
    for i, (line_no, e) in enumerate(shown_pairs, 1):
        kind = str(e.get("kind") or "patrol")
        klabel = audit_mod.KIND_LABELS.get(kind, kind)
        kcolor = KIND_COLORS.get(kind, "#6eb4ff")
        photo_path, pstatus, pnote = _photo_from_issues(e, audit_path, line_no, issues)
        if photo_path is not None:
            try:
                raw = photo_path.read_bytes()
                declared = str(e.get("photo_sha256") or "")
                if declared and hashlib.sha256(raw).hexdigest() != declared:
                    pstatus, pnote = "mismatch", "照片哈希不一致"
                uri = _data_uri_from_bytes(photo_path.suffix, raw)
                img_html = f'<img class="evidence" src="{uri}" alt="{esc(klabel)}证据">'
            except OSError:
                img_html = '<div class="photo none">照片不可读</div>'
                pstatus, pnote = "missing", "照片不可读"
            if pstatus == "mismatch":
                img_html += f'<div class="photo-warn">⚠️ {esc(pnote)}</div>'
        else:
            img_html = f'<div class="photo none">{esc(pnote)}</div>'

        meta_rows = []
        for key, val in _scalar_meta(e):
            meta_rows.append(f"<tr><th>{esc(key)}</th><td>{esc(val)}</td></tr>")
        meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
        leftover = {k: v for k, v in meta.items()
                    if not (isinstance(v, (str, int, float, bool)) or v is None)}
        details_html = ""
        if leftover:
            details_html = (
                "<details><summary>查看详细元数据</summary><pre>"
                + esc(json.dumps(leftover, ensure_ascii=False, indent=2))
                + "</pre></details>")
        table_html = (f'<table class="meta">{"".join(meta_rows)}</table>'
                      if meta_rows else "")
        cards.append(f"""
        <article class="card" data-kind="{esc(kind)}">
          <div class="card-media">
            {img_html}
            <div class="idx">#{i} · 行 {total - i + 1}</div>
          </div>
          <div class="card-body">
            <div class="card-top">{badge(klabel, kcolor)}<time>{esc(_fmt_ts(e.get('ts')))}</time></div>
            <h2>{esc(friendly_patrol_summary(e.get('title') or e.get('action') or '事件', fallback='事件'))}</h2>
            <p class="summary">{esc(friendly_patrol_summary(e.get('summary') or ''))}</p>
            {table_html}
            {details_html}
          </div>
        </article>""")

    chain_html = (
        f'<span class="pill ok">哈希链 OK · {chain.get("count", total)} 条</span>'
        if chain.get("ok") else
        f'<span class="pill bad">哈希链断裂 @第 {chain.get("broken_at")} 条'
        f'（{esc(str(chain.get("reason") or ""))}）</span>')
    if photos.get("ok"):
        photo_html = (f'<span class="pill ok">照片证据 '
                      f'{photos.get("ok_count", 0)}/{photos.get("total", 0)} 校验通过</span>')
    else:
        photo_html = (f'<span class="pill bad">照片缺失 {photos.get("missing", 0)} · '
                      f'哈希不一致 {photos.get("mismatch", 0)}</span>')
    body = "\n".join(cards) if cards else (
        '<div class="empty">还没有复盘记录：完成一次巡检或做菜后重新生成。</div>')
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<style>
  :root {{ --bg:#0d121d; --card:#18202e; --card2:#222c3e; --fg:#f4f9ff;
           --muted:#93a0b3; --ok:#29ae98; --bad:#eb545c; --line:#2c394e; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--fg);
         font:15px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans SC",sans-serif; }}
  header {{ padding:24px 20px 14px; border-bottom:1px solid var(--line); }}
  h1 {{ margin:0 0 6px; font-size:22px; }}
  .sub {{ color:var(--muted); font-size:13px; word-break:break-all; }}
  .pills {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; }}
  .pill {{ padding:4px 10px; border-radius:999px; font-size:12px; border:1px solid var(--line); }}
  .pill.ok {{ color:var(--ok); border-color:var(--ok); }}
  .pill.bad {{ color:var(--bad); border-color:var(--bad); }}
  .stats {{ display:flex; flex-wrap:wrap; gap:10px; margin-top:12px; }}
  .stat {{ background:var(--card); border:1px solid var(--line); border-radius:10px;
           padding:8px 12px; font-size:13px; color:var(--muted); }}
  .stat b {{ color:var(--fg); font-size:16px; margin-left:4px; }}
  main {{ max-width:900px; margin:0 auto; padding:16px 14px 40px; }}
  .card {{ display:grid; grid-template-columns:220px 1fr; gap:14px;
           background:var(--card); border:1px solid var(--line); border-radius:14px;
           padding:12px; margin-bottom:14px; }}
  .card-media {{ position:relative; }}
  .evidence {{ width:100%; aspect-ratio:4/3; object-fit:cover; border-radius:10px;
               background:#0b1018; display:block; }}
  .photo.none {{ width:100%; aspect-ratio:4/3; border-radius:10px; background:#0b1018;
                 display:flex; align-items:center; justify-content:center;
                 color:var(--muted); font-size:13px; }}
  .photo-warn {{ color:var(--bad); font-size:12px; margin-top:4px; }}
  .idx {{ position:absolute; left:6px; top:6px; background:rgba(13,18,29,.82);
          color:var(--muted); font-size:11px; padding:2px 6px; border-radius:6px; }}
  .card-top {{ display:flex; justify-content:space-between; gap:8px; align-items:center; }}
  .badge {{ display:inline-flex; align-items:center; gap:6px; padding:2px 8px;
            border-radius:999px; background:var(--card2); color:var(--c); font-size:12px; }}
  .badge i {{ width:8px; height:8px; border-radius:50%; background:var(--c); display:inline-block; }}
  time {{ color:var(--muted); font-size:12px; }}
  h2 {{ font-size:16px; margin:8px 0 4px; }}
  .summary {{ margin:0 0 8px; color:#d8e2ef; }}
  table.meta {{ width:100%; border-collapse:collapse; font-size:12px; }}
  table.meta th, table.meta td {{ text-align:left; padding:3px 6px; border-top:1px solid var(--line);
                                  vertical-align:top; word-break:break-word; }}
  table.meta th {{ color:var(--muted); font-weight:500; width:84px; }}
  details {{ margin-top:6px; font-size:12px; color:var(--muted); }}
  pre {{ white-space:pre-wrap; word-break:break-word; background:#0b1018;
         padding:8px; border-radius:8px; overflow:auto; }}
  .empty {{ padding:40px 16px; text-align:center; color:var(--muted); }}
  @media (max-width:600px) {{
    .card {{ grid-template-columns:1fr; }}
    .card-media {{ max-width:100%; }}
  }}
</style>
</head>
<body>
<header>
  <h1>{esc(title)}</h1>
  <div class="sub">数据源：{esc(str(audit_path))} · 生成时间：{esc(_fmt_ts(time.time()))}</div>
  <div class="pills">{chain_html}{photo_html}</div>
  <div class="stats">
    <div class="stat">事件总数<b>{total}</b></div>
    <div class="stat">巡检<b>{summary['counts']['patrol']}</b></div>
    <div class="stat">食材池<b>{summary['counts']['pool']}</b></div>
    <div class="stat">选菜<b>{summary['counts']['select']}</b></div>
    <div class="stat">做菜<b>{summary['counts']['cook']}</b></div>
  </div>
</header>
<main>
{body}
</main>
</body>
</html>
"""
    return doc, {"chain": chain, "photos": photos, "summary": summary}


def generate_report(audit_path: str | Path, out_path: str | Path | None = None,
                    *, limit: int = 0, title: str | None = None) -> dict:
    audit_path = Path(audit_path)
    if out_path is None:
        out_path = audit_path.parent / "audit_report.html"
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    is_md = out_path.suffix.lower() in (".md", ".markdown")
    report_title = title or "厨房复盘审计报告"
    if is_md:
        text, meta = build_markdown(audit_path, limit=limit, title=report_title)
    else:
        text, meta = build_html(audit_path, limit=limit, title=report_title)
    out_path.write_text(text, encoding="utf-8")
    meta = dict(meta)
    meta.update({"out": str(out_path), "format": "md" if is_md else "html",
                 "ok": bool(meta["chain"].get("ok")) and bool(meta["photos"].get("ok"))})
    return meta


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成厨房复盘审计报告（Markdown / 单文件 HTML）")
    ap.add_argument("--audit", default="data/audit.jsonl",
                    help="audit.jsonl 路径（默认 data/audit.jsonl）")
    ap.add_argument("--out", default=None,
                    help="输出路径（.md → Markdown；其它后缀 → 单文件 HTML；默认与审计同目录 audit_report.html）")
    ap.add_argument("--limit", type=int, default=0,
                    help="最多导出多少条（最新在前；0=全部）")
    ap.add_argument("--title", default=None, help="报告标题")
    args = ap.parse_args(argv)
    meta = generate_report(args.audit, args.out, limit=args.limit, title=args.title)
    chain = meta["chain"]
    photos = meta["photos"]
    print(f"报告已生成：{meta['out']}（{meta['format']}，"
          f"链 {'OK' if chain.get('ok') else '断@' + str(chain.get('broken_at'))}，"
          f"照片 {photos.get('ok_count', 0)}/{photos.get('total', 0)} 通过）")
    return 0 if meta["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())