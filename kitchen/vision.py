#!/usr/bin/env python3
"""感知模块：图像/帧 -> MiniCPM-V（llama.cpp，OpenAI 兼容）-> 结构化隐患 JSON。

本地原型验证通过（2026-12-15，Mac + MiniCPM-V-4.6）。板上把 image 来源换成
CPM Harness 摄像头工具即可复用同一提示词与解析逻辑。
"""
from __future__ import annotations

import base64
import json
import re
import sys
import urllib.error
import urllib.request

from . import settings
from .camera import prepare_frame

DEFAULT_API = "http://127.0.0.1:8081/v1/chat/completions"
DEFAULT_MODEL = "MiniCPM-V-4_6-Q4_K_M.gguf"

PROMPT = (
    "你是「灶台哨兵」的感知模块。审视这帧画面，只输出 JSON："
    '{"scene":"场景", "person_present":true/false,'
    '"appliances":[{"name":"燃气灶|电炉盘|电磁炉|微波炉|空气炸锅|none",'
    '"state":"running|warm|off|unknown","evidence":"可见依据",'
    '"confidence":"高/中/低"}],'
    '"hazards":[{"item":"隐患名","confidence":"高/中/低",'
    '"evidence":"画面依据","action":"处置建议"}], "normal":true/false,'
    '"summary":"一句话结论"}。'
    "【判定纪律】① state 只看可见证据，**禁止由器具名称推断状态**"
    "（实测教训：先分类再判状态会把电磁炉误报成燃气灶）；"
    "② 电磁炉/电陶炉没有火焰，正在加热的证据 = 锅内沸腾 / 大量蒸汽 / "
    "面板灯或数码管亮起；"
    "③ 器具名只是辅助提示，拿不准 name 就填 none，不要为填名而编造；"
    "④ 看不清就报 unknown，不要猜。一切正常则 normal=true 且 hazards 为空。"
)

_CONF_MAP = {"高": 0.9, "中": 0.6, "低": 0.3}


def analyze_image(
    path: str,
    api: str | None = None,
    model: str | None = None,
    prompt: str = PROMPT,
    timeout: int = 120,
) -> dict:
    """返回 {"scene":..., "hazards":[...], "normal":bool, "summary":...}。

    未显式传参时按 KITCHEN_ENV（dev/qa/prod）取 model.api_base / model.model。
    """
    api = api or settings.model_endpoint(DEFAULT_API)
    model = model or settings.get("model.model", DEFAULT_MODEL)
    path = prepare_frame(path)          # 红线：送模型前压到 max_side≤800（mimic 覆盖）
    b64 = base64.b64encode(open(path, "rb").read()).decode()
    body = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": prompt},
            ],
        }],
        "max_tokens": 900,
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        api, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    # 网络层异常按「判定失败」处理（与 cooking._ask_vision 同口径；探针 D3）：
    # 交给 patrol 的 unknown-转人工降级，不把异常穿透到调用方
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.load(resp)
        text = out["choices"][0]["message"]["content"]
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"[kitchen] 视觉请求失败：{type(e).__name__}: {e}", file=sys.stderr)
        return {"scene": "", "hazards": [], "normal": False,
                "summary": f"判定失败（{type(e).__name__}）", "confidence": "未知"}
    return parse_verdict(text)


def parse_verdict(text: str) -> dict:
    """容错解析模型输出为结构化事件。"""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {"scene": "", "hazards": [], "normal": False,
                "summary": "解析失败", "_raw": text[:200]}
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"scene": "", "hazards": [], "normal": False,
                "summary": "JSON 损坏", "_raw": text[:200]}
    # 模型偶发把 hazards/appliances 写成字符串/数字（探针 Z3）：非列表当空，不崩
    d["hazards"] = d.get("hazards") if isinstance(d.get("hazards"), list) else []
    d["appliances"] = (d.get("appliances")
                       if isinstance(d.get("appliances"), list) else [])
    # 列表内层类型漂移（探针 O1）：弱模型会把 hazards 写成 ["干烧"]、
    # appliances 写成 ["燃气灶"]。统一规整成 dict：字符串隐患收成低置信条目，
    # 非 dict 器具（无状态可依）丢弃；否则 patrol/summarize/fuse 会连环崩。
    clean_h = []
    for h in d["hazards"]:
        if isinstance(h, dict):
            clean_h.append(h)
        elif isinstance(h, str) and h.strip():
            clean_h.append({"item": h.strip(), "confidence": "低",
                            "evidence": "", "action": "", "score": 0.0})
    d["hazards"] = clean_h
    d["appliances"] = [a for a in d["appliances"]
                       if isinstance(a, dict) and a.get("name")]
    for h in d["hazards"]:
        h.setdefault("item", "")
        h["score"] = _CONF_MAP.get(h.get("confidence", ""), 0.0)
    for a in d["appliances"]:
        if a["name"] != "none":
            a["score"] = _CONF_MAP.get(a.get("confidence", ""), 0.0)
    return d


if __name__ == "__main__":
    import sys
    print(json.dumps(analyze_image(sys.argv[1]), ensure_ascii=False, indent=2))
