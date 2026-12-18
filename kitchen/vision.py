#!/usr/bin/env python3
"""感知模块：图像/帧 -> MiniCPM-V（llama.cpp，OpenAI 兼容）-> 结构化隐患 JSON。

本地原型验证通过（2026-12-15，Mac + MiniCPM-V-4.6）。板上把 image 来源换成
CPM Harness 摄像头工具即可复用同一提示词与解析逻辑。
"""
from __future__ import annotations

import base64
import json
import re
import urllib.request

DEFAULT_API = "http://127.0.0.1:8081/v1/chat/completions"
DEFAULT_MODEL = "MiniCPM-V-4_6-Q4_K_M.gguf"

PROMPT = (
    "你是「居家安全哨兵」的感知模块。请审视这帧画面，输出中文 JSON："
    '{"scene":"场景描述", "hazards":[{"item":"隐患名","confidence":"高/中/低",'
    '"evidence":"画面依据","action":"处置建议"}], "normal":true/false,'
    '"summary":"一句话结论"}。排查：燃气/明火、积水、电线外露、跌倒风险、'
    "消防通道、陌生人、杂物堆积。一切正常则 normal=true 且 hazards 为空。"
)

_CONF_MAP = {"高": 0.9, "中": 0.6, "低": 0.3}


def analyze_image(
    path: str,
    api: str = DEFAULT_API,
    model: str = DEFAULT_MODEL,
    prompt: str = PROMPT,
    timeout: int = 120,
) -> dict:
    """返回 {"scene":..., "hazards":[...], "normal":bool, "summary":...}。"""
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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        out = json.load(resp)
    text = out["choices"][0]["message"]["content"]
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
    for h in d.get("hazards", []):
        h["score"] = _CONF_MAP.get(h.get("confidence", ""), 0.0)
    return d


if __name__ == "__main__":
    import sys
    print(json.dumps(analyze_image(sys.argv[1]), ensure_ascii=False, indent=2))
