#!/usr/bin/env python3
"""手机补拍上传收件箱 —— 设备主动请求手机补图（厨师端空状态「手机补图」按钮）。

职责边界（与 PITCH §3.1 三触点对齐，2026-12-20 落地；2026-12-22 并入统一家庭站）：
- ① 采集补位：手机竖拍冰箱内腔 → POST 图片到收件箱 → collect() 交给
  cooking.inventory_from_photos 多帧合并（本文件只管「收 + 验 + 去重 + 交」）；
- 触发方式是「设备主动请求」：request() 写结构化上传请求事件，手机端/推送
  通道读它去拍照；这是常驻设备相对手机 App 的真正增量；
- 线上形态：板端统一站 `kitchen/console.py`（8770）内嵌「拍照入本」Tab，直接复用
  本文件的 `PhotoInbox`，通过 `/api/photo/upload|status|history|photo/<name>` 暴露；
  鉴权统一由 ConsoleApp 的 `--token` 负责，不再单独部署 8765 第二服务和第二套 token；
- 独立 `PhotoInbox.handler()` / `python3 -m kitchen.photo_inbox` 保留为 dev 调试与
  契约测试入口（默认端口 8765）；板上仍可通过 CPM Harness 工具把图片写进同一个
  inbox 目录，文件名/校验规则不变，上层逻辑零改动。

诚实口径：
- 独立入口默认只绑 127.0.0.1，`--lan` 才对外网卡；统一站默认由 `scripts/console.py`
  控制绑定与可选 `--token`，只在可信局域网使用，不承载健康/身份敏感数据；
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
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#f4f6f8">
<title>帮厨房记食材</title><style>
:root{--bg:#f4f6f8;--card:#fff;--ink:#14181f;--muted:#5f6b7a;--line:#e3e8ee;
  --accent:#0f8f7b;--ok:#15803d;--err:#b91c1c;--soft:#f1f5f9}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{font-family:system-ui,-apple-system,"PingFang SC",sans-serif;margin:0 auto;max-width:640px;
  padding:max(16px,env(safe-area-inset-top)) 16px calc(28px + env(safe-area-inset-bottom));
  background:var(--bg);color:var(--ink);font-size:16px;line-height:1.55}
.hero{padding:4px 2px 12px}
.eyebrow{font-size:12px;letter-spacing:.08em;color:var(--accent);font-weight:700;margin:0 0 4px}
h1{font-size:26px;line-height:1.2;margin:0 0 6px;letter-spacing:-.02em}
.lead{margin:0;color:var(--muted);font-size:14px}
.steps{display:flex;gap:6px;list-style:none;padding:0;margin:14px 0 4px;font-size:12px;color:var(--muted)}
.steps li{flex:1;background:#e9eef3;border-radius:10px;padding:8px 5px;text-align:center;
  line-height:1.35;min-height:44px;display:flex;align-items:center;justify-content:center}
.steps li b{display:inline-block;width:18px;height:18px;line-height:18px;border-radius:50%;
  background:#aab6c4;color:#fff;margin-right:4px;font-size:11px;text-align:center;flex:0 0 auto}
.steps li.on{background:#e6f6f2;color:#0b6b5d;font-weight:700}
.steps li.on b{background:var(--accent)}
.steps li.done{background:#ecfdf3;color:var(--ok)}
.steps li.done b{background:var(--ok)}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px;
  margin-bottom:12px;box-shadow:0 2px 8px rgba(15,23,42,.04)}
.card h2{font-size:15px;margin:0 0 10px;display:flex;justify-content:space-between;
  align-items:center;gap:8px}
.card h2 small{font-weight:400;color:var(--muted);font-size:12px}
#f{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none}
.shot{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;
  width:100%;min-height:120px;border:2px dashed #94a3b8;border-radius:14px;background:var(--soft);
  color:var(--ink);cursor:pointer;text-align:center;padding:14px;user-select:none}
.shot:active{transform:scale(.995);background:#e8eef5}
.shot svg{width:34px;height:34px;stroke:var(--accent);fill:none;stroke-width:1.8;
  stroke-linecap:round;stroke-linejoin:round}
.shot .t{font-size:17px;font-weight:700}
.shot .s{font-size:12px;color:var(--muted)}
.tip{font-size:12px;color:var(--muted);margin:8px 2px 0;line-height:1.45}
#prevWrap{display:none;gap:12px;align-items:center;margin-top:12px;background:var(--soft);
  border-radius:12px;padding:8px}
#prev{width:88px;height:88px;object-fit:cover;border-radius:10px;background:#dbe3ec;flex:0 0 auto}
.fmeta{flex:1;min-width:0;font-size:12px;color:var(--muted);word-break:break-all}
.fmeta b{display:block;color:var(--ink);font-size:13px;margin-bottom:2px}
.mini{background:#fff;border:1px solid var(--line);border-radius:10px;padding:8px 10px;
  font-size:12px;color:var(--ink);min-height:44px;cursor:pointer}
button.primary{width:100%;min-height:56px;font-size:17px;font-weight:700;border:0;
  border-radius:12px;background:var(--accent);color:#fff;margin-top:12px;cursor:pointer}
button.primary:disabled{background:#a8b3c1;cursor:not-allowed}
button.primary:active:not(:disabled){filter:brightness(.94)}
#msg{font-size:14px;margin-top:12px;min-height:22px;line-height:1.45;font-weight:600}
.ok{color:var(--ok)}.err{color:var(--err)}
#done{display:none;margin-top:12px;background:#ecfdf3;border:1px solid #a7e3c4;
  border-radius:12px;padding:12px}
#done .hd{font-size:16px;font-weight:700;color:#166534;margin-bottom:4px}
#done p{margin:0 0 10px;font-size:13px;color:#166534}
#again{width:100%;min-height:46px;border:1px solid #86d3ac;background:#fff;color:#166534;
  border-radius:10px;font-size:14px;font-weight:600;cursor:pointer}
.status-main{font-size:17px;font-weight:700;margin:0 0 4px}
.status-sub{font-size:13px;color:var(--muted);margin:0}
.wait-cap{font-size:12px;color:var(--muted);margin:0 0 6px}
#waitWrap{margin-top:10px}
#waitRows{display:flex;gap:8px;overflow-x:auto;padding:2px 0}
#waitRows img{width:64px;height:64px;object-fit:cover;border-radius:9px;background:#dbe3ec;
  flex:0 0 auto;cursor:zoom-in;border:2px solid #a7e3c4}
details{margin-top:10px;font-size:12px;color:var(--muted)}
summary{cursor:pointer;min-height:32px;display:flex;align-items:center}
#hist{display:flex;flex-direction:column;gap:8px}
.hist-row{display:flex;gap:10px;align-items:center;padding:8px;border-radius:12px;background:var(--soft)}
.hist-row img,.hist-ph{width:64px;height:64px;border-radius:9px;object-fit:cover;
  background:#dbe3ec;flex:0 0 auto}
.hist-row img{cursor:zoom-in}
.hist-ph{display:flex;align-items:center;justify-content:center;font-size:11px;color:var(--muted)}
.hist-body{min-width:0;flex:1}
.hist-name{font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hist-meta{font-size:12px;color:var(--muted);margin-top:2px;display:flex;gap:6px;
  align-items:center;flex-wrap:wrap}
.pill{display:inline-block;background:#e6f6f2;color:#0b6b5d;border-radius:999px;
  padding:1px 7px;font-size:11px;font-weight:600}
.empty{font-size:13px;color:var(--muted);margin:0;padding:6px 0}
footer{font-size:12px;color:var(--muted);padding:6px 4px 0;line-height:1.5}
#viewer{position:fixed;inset:0;background:rgba(6,10,18,.88);display:none;align-items:center;
  justify-content:center;padding:20px;z-index:50}
#viewer img{max-width:100%;max-height:80vh;border-radius:10px}
#viewer button{position:absolute;top:max(14px,env(safe-area-inset-top));right:14px;
  min-width:48px;min-height:48px;border:0;border-radius:50%;background:#fff;color:#111;
  font-size:18px;font-weight:700;cursor:pointer}
</style></head><body>
<header class="hero">
  <p class="eyebrow">松果 CAM · 家人协作</p>
  <h1>帮忙补张照片</h1>
  <p class="lead">拍一张冰箱或橱柜里面的照片，传回来我帮你记进今天的食材本。只在家里局域网使用，放心拍。</p>
  <ol class="steps" aria-label="上传步骤">
    <li id="s1" class="on"><b>1</b>拍一张</li>
    <li id="s2"><b>2</b>传给我</li>
    <li id="s3"><b>3</b>回板子收下</li>
  </ol>
</header>
<main>
<section class="card" aria-labelledby="shotTitle">
  <input id="f" type="file" accept="image/*" capture="environment" onchange="pick(this)">
  <label for="f" class="shot" id="shot">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8.5A2.5 2.5 0 0 1 5.5 6h2l1.2-1.6h6.6L16.5 6h2A2.5 2.5 0 0 1 21 8.5v8A2.5 2.5 0 0 1 18.5 19h-13A2.5 2.5 0 0 1 3 16.5z"/><circle cx="12" cy="12.5" r="3.3"/></svg>
    <span class="t" id="shotTitle">拍冰箱 / 橱柜</span>
    <span class="s">点这里调用相机；桌面端可选图片</span>
  </label>
  <div id="prevWrap">
    <img id="prev" alt="待上传照片预览">
    <div class="fmeta"><b id="fname">照片</b><span id="fsize"></span></div>
    <button type="button" class="mini" onclick="resetShot()">重选</button>
  </div>
  <p class="tip">怎么拍更准：冰箱开门拍整层；橱柜拉开门拍一层，避开反光和手指。</p>
  <button id="b" class="primary" onclick="up()" disabled>上传照片</button>
  <div id="msg" role="status" aria-live="polite"></div>
  <div id="done" role="status">
    <div class="hd">✓ 收到啦，谢谢你</div>
    <p>回到松果 CAM 屏幕点「收补图」，我就把照片记进今天的食材本。</p>
    <button type="button" id="again" onclick="resetShot()">再拍一张（冰箱 / 橱柜）</button>
  </div>
</section>
<section class="card" aria-labelledby="statusTitle">
  <h2 id="statusTitle">家里的食材本 <small id="stBadge"></small></h2>
  <p class="status-main" id="st">读取中…</p>
  <p class="status-sub" id="ev">正在读取上传记录…</p>
  <div id="waitWrap" style="display:none">
    <p class="wait-cap">这些已经收到啦，等板子点「收补图」就记进食材本（点图看大图）：</p>
    <div id="waitRows"></div>
  </div>
  <details><summary>技术计数（排障用）</summary><div id="raw" style="margin-top:6px"></div></details>
</section>
<section class="card" aria-labelledby="histTitle">
  <h2 id="histTitle">已经记进食材本的照片 <small>最近 30 张 · 只读</small></h2>
  <div id="hist"><p class="empty">加载中…</p></div>
</section>
</main>
<footer>照片只在家里局域网流转，不上传公网；回板子点「收补图」，我就记进今天的食材本。</footer>
<div id="viewer" onclick="if(event.target===this)closeView()">
  <button type="button" onclick="closeView()" aria-label="关闭">✕</button>
  <img id="viewerImg" alt="已并入照片大图">
</div>
<script>
var TOKEN="__TOKEN__";
var chosen=null, previewUrl=null, pickSeq=0;
var MAX_EDGE=1600, COMPRESS_OVER=2500000, LIMIT=12000000;
function $(id){return document.getElementById(id)}
function H(){return TOKEN?{'X-Token':TOKEN}:{}}
function F(p){
  var ctl=(typeof AbortController!=='undefined')?new AbortController():null;
  var to=ctl?setTimeout(function(){ctl.abort()},4000):null;
  var opt={headers:H()}; if(ctl)opt.signal=ctl.signal;
  return fetch(p,opt).finally(function(){if(to)clearTimeout(to)});
}
function show(t,c){var m=$('msg'); if(!m)return; m.textContent=t; m.className=c||''}
function fmtSize(n){
  if(!n)return '';
  if(n<1024)return n+' B';
  if(n<1048576)return Math.round(n/1024)+' KB';
  return (n/1048576).toFixed(1)+' MB';
}
function fmtTime(ts){
  if(!ts)return '时间未知';
  var d=new Date(ts*1000); if(isNaN(d.getTime()))return '时间未知';
  var hm=('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2);
  if(d.toDateString()===new Date().toDateString())return '今天 '+hm;
  return (d.getMonth()+1)+'月'+d.getDate()+'日 '+hm;
}
function compressImage(file){
  return new Promise(function(resolve,reject){
    var img=new Image();
    img.onload=function(){
      try{
        var w=img.naturalWidth||img.width, h=img.naturalHeight||img.height;
        if(!w||!h){reject(new Error('empty'));return}
        var sc=Math.min(1,MAX_EDGE/Math.max(w,h));
        var cw=Math.max(1,Math.round(w*sc)), ch=Math.max(1,Math.round(h*sc));
        var cv=document.createElement('canvas'); cv.width=cw; cv.height=ch;
        var ctx=cv.getContext('2d'); if(!ctx){reject(new Error('no ctx'));return}
        ctx.fillStyle='#fff'; ctx.fillRect(0,0,cw,ch);
        ctx.drawImage(img,0,0,cw,ch);
        cv.toBlob(function(blob){
          if(!blob){reject(new Error('no blob'));return}
          var nm=String(file.name||'photo').replace(/[.][^.]+$/,'')+'.jpg';
          resolve(new File([blob],nm,{type:'image/jpeg',lastModified:Date.now()}));
        },'image/jpeg',0.82);
      }catch(e){reject(e)}
    };
    img.onerror=function(){reject(new Error('decode'))};
    img.src=URL.createObjectURL(file);
  });
}
async function prepareShot(f,seq){
  var use=f;
  try{
    if(f.size>COMPRESS_OVER){
      var small=await compressImage(f);
      if(small&&small.size<f.size&&small.size<=LIMIT)use=small;
    }
  }catch(e){}
  if(seq!==pickSeq||!chosen)return;
  if(use!==f){
    chosen=use;
    if(previewUrl){try{URL.revokeObjectURL(previewUrl)}catch(e){}}
    previewUrl=URL.createObjectURL(use);
    $('prev').src=previewUrl;
    $('fname').textContent=use.name;
    $('fsize').textContent='已优化 '+fmtSize(use.size)+'（原 '+fmtSize(f.size)+'）· 待上传';
  }
  if(use.size>LIMIT){
    $('b').disabled=true;
    show('这张照片超过 12MB，自动压缩未成功，请重拍或换小点的图','err'); return;
  }
  $('b').disabled=false;
  show(use!==f?'已压缩到 '+fmtSize(use.size)+'，点「上传照片」':'已选好照片，点「上传照片」','');
}
function setStep(n){
  ['s1','s2','s3'].forEach(function(id,i){
    var el=$(id); if(!el)return;
    el.className=(i+1<n)?'done':((i+1===n)?'on':'');
  });
}
function pick(input){
  var f=input.files&&input.files[0]; if(!f)return;
  var seq=++pickSeq;
  chosen=f;
  if(previewUrl){try{URL.revokeObjectURL(previewUrl)}catch(e){}}
  previewUrl=URL.createObjectURL(f);
  $('prev').src=previewUrl;
  $('fname').textContent=f.name||'照片';
  $('fsize').textContent=(f.type||'图片')+' · '+fmtSize(f.size)+' · 处理中…';
  $('prevWrap').style.display='flex';
  $('done').style.display='none';
  $('shot').style.display='none';
  $('b').style.display='block';
  $('b').disabled=true;
  $('b').textContent='上传照片';
  setStep(2);
  show(f.size>COMPRESS_OVER?'正在压缩大图，稍等…':'正在检查照片…','');
  prepareShot(f,seq);
}
function resetShot(){
  var inp=$('f'); try{inp.value=''}catch(e){}
  pickSeq++; chosen=null;
  if(previewUrl){try{URL.revokeObjectURL(previewUrl)}catch(e){} previewUrl=null;}
  $('prevWrap').style.display='none';
  try{$('prev').removeAttribute('src')}catch(e){}
  $('shot').style.display='flex';
  $('b').style.display='block';
  $('b').disabled=true;
  $('b').textContent='上传照片';
  $('done').style.display='none';
  setStep(1); show('','');
  try{window.scrollTo({top:0,behavior:'smooth'})}catch(e){window.scrollTo(0,0)}
}
function renderPending(rows){
  var wrap=$('waitWrap'), box=$('waitRows'); if(!wrap||!box)return;
  box.innerHTML='';
  var pq=TOKEN?('?token='+encodeURIComponent(TOKEN)):'';
  (rows||[]).forEach(function(x){
    if(!x||!x.photo)return;
    var img=document.createElement('img'); img.loading='lazy'; img.alt='等板子收下的照片';
    img.src='/photo/'+encodeURIComponent(x.photo)+pq;
    img.onclick=(function(src){return function(){openView(src)}})(img.src);
    box.appendChild(img);
  });
  wrap.style.display=box.children.length?'block':'none';
}
function loadStatus(){
  F('/status').then(function(r){if(!r.ok)throw new Error(r.status);return r.json()}).then(function(j){
    var waiting=Number((j.waiting!==undefined?j.waiting:j.pending)||0);
    var pending=waiting, merged=Number(j.merged||j.consumed||0);
    var req=Number(j.upload_requests||0), rec=Number(j.received||0);
    var dup=Number(j.duplicates||0), rej=Number(j.rejected||0);
    var st=$('st'), ev=$('ev'), badge=$('stBadge');
    if(pending>0){
      st.textContent='已收到 '+pending+' 张，等板子点「收补图」';
      ev.textContent='回到松果 CAM 屏幕点「收补图」，我就把这些照片记进食材本。';
      badge.textContent='待收 '+pending+' 张';
      renderPending(j.waiting_rows||[]);
    }else if(merged>0){
      st.textContent='已记进食材本 '+merged+' 张';
      ev.textContent='板子已经记下这些食材啦，下一顿缺什么再拍给我。';
      badge.textContent='已同步';
      renderPending([]);
    }else{
      st.textContent='食材本里还没有新照片';
      ev.textContent='拍一张冰箱或橱柜里面的照片，传回来再回板子点「收补图」。';
      badge.textContent='';
      renderPending([]);
    }
    if(rej>0)ev.textContent+=' 有 '+rej+' 张没认出来，展开下面的技术计数看原因。';
    $('raw').textContent='请求 '+req+' · 收到 '+rec+' · 重复 '+dup+' · 拒绝 '+rej+' · 合并 '+merged;
  }).catch(function(){
    $('st').textContent='暂时没读到状态，不影响你传照片';
    $('ev').textContent='传好后回松果 CAM 屏幕点「收补图」就行。';
    $('stBadge').textContent='';
    renderPending([]);
  });
}
function openView(src){$('viewerImg').src=src; $('viewer').style.display='flex';}
function closeView(){$('viewer').style.display='none'; $('viewerImg').removeAttribute('src');}
function loadHistory(){
  F('/history').then(function(r){if(!r.ok)throw new Error(r.status);return r.json()}).then(function(j){
    var h=$('hist'); h.innerHTML='';
    var rows=Array.isArray(j.rows)?j.rows:[];
    if(!rows.length){
      var p=document.createElement('p'); p.className='empty';
      p.textContent='食材本里还没有照片'; h.appendChild(p); return;
    }
    rows.forEach(function(x){
      var row=document.createElement('div'); row.className='hist-row';
      var pq=TOKEN?('?token='+encodeURIComponent(TOKEN)):'';
      if(x.photo){
        var img=document.createElement('img'); img.loading='lazy'; img.alt='已并入照片';
        img.src='/photo/'+encodeURIComponent(x.photo)+pq;
        img.onclick=(function(src){return function(){openView(src)}})(img.src);
        row.appendChild(img);
      }else{
        var ph=document.createElement('div'); ph.className='hist-ph'; ph.textContent='无缩略图';
        row.appendChild(ph);
      }
      var body=document.createElement('div'); body.className='hist-body';
      var nm=String(x.name||'照片').replace(/^[0-9a-f]{16}_/i,'');
      var name=document.createElement('div'); name.className='hist-name'; name.textContent=nm;
      body.appendChild(name);
      var meta=document.createElement('div'); meta.className='hist-meta';
      var when=document.createElement('span'); when.textContent=fmtTime(x.ts); meta.appendChild(when);
      var pill=document.createElement('span'); pill.className='pill'; pill.textContent='已并入';
      meta.appendChild(pill); body.appendChild(meta); row.appendChild(body); h.appendChild(row);
    });
  }).catch(function(){
    var h=$('hist'); h.innerHTML='';
    var p=document.createElement('p'); p.className='empty';
    p.textContent='历史读取失败，不影响上传'; h.appendChild(p);
  });
}
async function up(){
  var inp=$('f');
  var f=chosen||(inp&&inp.files&&inp.files[0]);
  if(!f){show('先选一张照片','err');return}
  if(f.size>LIMIT){
    show('照片太大（超过 12MB），自动压缩未成功，请换张小点的或重拍','err'); return;
  }
  chosen=f;
  var b=$('b'); b.disabled=true; b.textContent='上传中…'; show('上传中…','');
  try{
    var buf=await f.arrayBuffer();
    var hdr=Object.assign({'Content-Type':f.type||'application/octet-stream'},H());
    var r=await fetch('/upload?name='+encodeURIComponent(f.name||'fridge.jpg'),
      {method:'POST',headers:hdr,body:buf});
    var j=await r.json();
    if(j.ok){
      if(j.duplicate){show('这张已经收到啦，回板子点「收补图」','ok')}
      else{show('上传成功，回板子点「收补图」','ok')}
      setStep(3);
      $('done').style.display='block';
      $('shot').style.display='none';
      $('b').style.display='none';
      if(previewUrl && f!==((inp&&inp.files&&inp.files[0])||null)){
        $('fsize').textContent='已优化 · 已传好 · 回板子点「收补图」';
      }else{
        $('fsize').textContent='已传好 · 回板子点「收补图」';
      }
      loadStatus(); loadHistory();
    }else{
      $('b').style.display='block';
      $('b').textContent='重新上传';
      show('上传失败：'+(j.message||'请再试一次'),'err');
    }
  }catch(e){$('b').style.display='block'; $('b').textContent='重新上传'; show('上传没成功，请检查网络后再试','err')}
  finally{b.disabled=!(chosen||(inp&&inp.files&&inp.files[0]))}
}
document.addEventListener('keydown',function(e){if(e.key==='Escape')closeView()});
loadStatus();loadHistory();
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

    def waiting_items(self, limit: int = 12) -> list[dict]:
        """收件箱里还没被板子 collect 消费的图（按内容哈希排除已消费）。"""
        with self._lock:
            consumed = self._consumed()
            rows: list[dict] = []
            for p in self.inbox_dir.glob("*"):
                if not p.is_file() or p.suffix.lower() not in VALID_SUFFIX:
                    continue
                try:
                    h = _sha(p.read_bytes())
                    mt = p.stat().st_mtime
                except OSError:
                    continue
                if h in consumed:
                    continue
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                rows.append({"ts": round(mt, 3), "sha256": h,
                             "name": p.name, "photo": p.name, "bytes": size})
            rows.sort(key=lambda r: r["ts"], reverse=True)
            return rows[: _safe_limit(limit, default=12)]

    def status(self) -> dict:
        """只读状态：待收/已消费 + 事件计数（手机/网页状态面用）。"""
        ev = self._events()
        waiting = self.waiting_items(limit=200)

        def count(kind: str) -> int:
            return sum(1 for e in ev if e.get("kind") == kind)

        ts_vals = [v for v in (_safe_ts(e.get("ts")) for e in ev)
                   if v is not None]
        return {
            **self.stats(),
            # stats()["pending"] 是收件箱文件数（含已消费留档，自测契约保持）；
            # waiting 才是「还没并入盘点」的真实待收数，手机状态卡用它。
            "waiting": len(waiting),
            "waiting_rows": waiting[:12],
            "upload_requests": count("upload_request"),
            "received": count("upload_received"),
            "duplicates": count("upload_duplicate"),
            "rejected": count("upload_rejected"),
            "merged": count("upload_consumed"),
            "last_event_ts": max(ts_vals, default=0.0),
        }

    def history(self, limit: int = 30) -> list[dict]:
        """只读回看：最近消费的图片（时间/哈希/可访问文件名），缩略图走 /photo。"""
        deleted = self._deleted_names()
        rows = []
        for rec in _read_dicts(self.consumed_path):
            h = rec.get("sha256")
            h = h.strip() if isinstance(h, str) else ""
            stored = str(rec.get("name", "") or "")  # 落盘时的实际文件名（已含 hash 前缀）
            if stored and stored in deleted:
                continue  # 管理台 rm 掉的照片不再出现在历史里
            # 兼容两种账本：新账 name 即 inbox 文件名；旧账可能只有原始名，回退拼前缀
            cand = stored if (stored and (self.inbox_dir / stored).is_file()) else (
                f"{h[:16]}_{stored}" if h and stored
                and (self.inbox_dir / f"{h[:16]}_{stored}").is_file() else "")
            try:
                size = (self.inbox_dir / cand).stat().st_size if cand else 0
            except OSError:
                size = 0
            rows.append({"ts": rec.get("ts"), "sha256": h, "name": stored,
                         "photo": cand, "bytes": size})
        return rows[::-1][:_safe_limit(limit)]

    def _deleted_names(self) -> set[str]:
        """管理台删除过的收件箱文件名（留痕事件，不删账本）。"""
        out: set[str] = set()
        for e in self._events():
            if e.get("kind") == "upload_deleted":
                nm = str(e.get("name") or "").strip()
                if nm:
                    out.add(nm)
        return out

    def detail(self, name: str) -> dict | None:
        """单张照片详情：文件名、大小、mtime、sha256、是否已并入。"""
        safe = os.path.basename(str(name or "").replace("\\", "/")).strip()
        if not safe or safe in (".", "..") or safe != str(name or "").strip():
            return None
        f = self.inbox_dir / safe
        if (not f.is_file()) or f.suffix.lower() not in VALID_SUFFIX:
            return None
        try:
            data = f.read_bytes()
            mt = f.stat().st_mtime
        except OSError:
            return None
        h = _sha(data)
        merged = False
        for rec in _read_dicts(self.consumed_path):
            rh = str(rec.get("sha256") or "").strip()
            rn = str(rec.get("name") or "").strip()
            if (rh and rh == h) or (rn and rn == safe):
                merged = True
                break
        return {"name": safe, "bytes": len(data), "mtime": round(mt, 3),
                "ts": round(mt, 3), "sha256": h,
                "waiting": not merged, "merged": merged}

    def delete(self, name: str) -> dict:
        """删除收件箱里的一张照片（管理台 rm）：basename 校验 + 留痕事件。

        只删磁盘文件，不改写 consumed.jsonl；history() 会按 upload_deleted 事件
        过滤掉已删除项，账本仍可审计。
        """
        with self._lock:
            safe = os.path.basename(str(name or "").replace("\\", "/")).strip()
            if not safe or safe in (".", "..") or safe != str(name or "").strip():
                return {"ok": False, "reason": "not_found", "message": "照片不存在"}
            f = self.inbox_dir / safe
            if (not f.is_file()) or f.suffix.lower() not in VALID_SUFFIX:
                return {"ok": False, "reason": "not_found", "message": "照片不存在"}
            try:
                size = f.stat().st_size
                f.unlink()
            except OSError as e:
                _append_jsonl(self.events_path, {
                    "ts": round(time.time(), 3), "kind": "upload_delete_failed",
                    "name": safe, "error": type(e).__name__,
                })
                return {"ok": False, "reason": "delete_failed",
                        "message": "照片删除失败，请稍后再试"}
            _append_jsonl(self.events_path, {
                "ts": round(time.time(), 3), "kind": "upload_deleted",
                "name": safe, "bytes": size,
            })
            return {"ok": True, "deleted": safe}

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
