#!/usr/bin/env python3
"""感知模块：图像/帧 -> MiniCPM-V（llama.cpp，OpenAI 兼容）-> 结构化隐患 JSON。

本地原型验证通过（2026-12-15，Mac + MiniCPM-V）；2026-12-23 升级默认 MiniCPM-V 4.7-1B。板上把 image 来源换成
CPM Harness 摄像头工具即可复用同一提示词与解析逻辑。
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

from . import settings
from .camera import image_data_url
from .perception import normalize_confidence, repair_hazard_item

DEFAULT_API = "http://127.0.0.1:8081/v1/chat/completions"
DEFAULT_MODEL = "MiniCPM-V-4_7-1B-Q4_K_M.gguf"

_CONF_MAP = {"高": 0.9, "中": 0.6, "低": 0.3}
_BOOL_TRUE = {"true", "yes", "是", "有", "在", "1"}
_BOOL_FALSE = {"false", "no", "否", "没有", "不在", "无", "0"}


def _norm_bool(value):
    """模型把布尔写成字符串/数字（探针 M2）：'false'/0 → False，'true'/1 → True。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in _BOOL_TRUE:
            return True
        if low in _BOOL_FALSE:
            return False
    return value


def _json_objects(text: str) -> list[dict]:
    """扫描文本里所有可严格解码的 JSON 对象（探针 M2：模型先复述 schema 再给答案）。

    旧实现用贪婪正则 `\\{.*\\}`：两段 JSON 之间夹解释文字时整段不是合法 JSON，
    直接判「解析失败/JSON 损坏」。按 `{` 起点逐个 raw_decode，取最后一个答案对象。
    """
    dec = json.JSONDecoder()
    out: list[dict] = []
    i = 0
    while True:
        j = text.find("{", i)
        if j < 0:
            break
        try:
            obj, end = dec.raw_decode(text, j)
        except json.JSONDecodeError:
            i = j + 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        i = max(end, j + 1)
    return out

PROMPT = (
    "你是「灶台哨兵」的感知模块，只负责厨房安全巡检。审视这帧画面，只输出一个合法 JSON 对象："
    '{"scene":"场景", "person_present":true/false,'
    '"appliances":[{"name":"燃气灶|电炉盘|电磁炉|微波炉|空气炸锅|none",'
    '"state":"running|warm|off|unknown","evidence":"可见依据",'
    '"confidence":"高/中/低"}],'
    '"hazards":[{"item":"具体可见的厨房安全隐患",'
    '"evidence":"画面依据（必须写出直接看到什么）","action":"处置建议",'
    '"confidence":"高/中/低"}], "normal":true/false,'
    '"summary":"一句话结论"}。'
    "【判定纪律】① state 只看可见证据，**禁止由器具名称推断状态**"
    "（实测教训：先分类再判状态会把电磁炉误报成燃气灶）；"
    "② 电磁炉/电陶炉没有火焰，正在加热的证据 = 锅内沸腾 / 大量蒸汽 / "
    "面板灯或数码管亮起；"
    "③ 器具名只是辅助提示，拿不准 name 就填 none，不要为填名而编造；"
    "没有器具时 appliances 必须是空数组 []，不要写字符串 \"none\"；"
    "appliances 数组里每个元素都必须是完整对象；"
    "④ 看不清就报 unknown，不要猜。一切正常则 normal=true 且 hazards 为空；"
    "⑤ hazards 只报直接威胁厨房安全的问题（明火离人、锅具干烧、燃气泄漏、"
    "水槽溢水、电器进水/冒烟、漏电、烫伤等）。桌面上的个人物品、瓶罐、"
    "收纳杂物、线材摆放等与厨房安全无关的居家杂物不属于安全隐患，"
    "不要写入 hazards 或 summary；normal=true 时 summary 只写「未见厨房安全隐患」，"
    "不要描述桌面个人物品、瓶罐或杂物；"
    "⑥ 每条 hazard 必须有非空 evidence，写出画面中直接看到的依据；"
    "没有依据就不要报；"
    "⑦ hazards 的 item 必须写画面里真实看到的具体隐患，禁止把字段名、"
    "示例文字或空泛占位词当作 item。"
)

def _safe_retry_count(raw, default: int = 1) -> int:
    if isinstance(raw, bool):
        return default
    try:
        n = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, min(4, n))


def _safe_delay(raw, default: float = 0.4) -> float:
    if isinstance(raw, bool):
        return default
    try:
        v = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(v) or v < 0:
        return default
    return min(v, 5.0)


def _retryable_error(exc: BaseException) -> bool:
    """瞬时网络/服务端错误才重试：4xx（除 429）参数/鉴权错重试只会浪费。"""
    if isinstance(exc, urllib.error.HTTPError):
        code = getattr(exc, "code", 0) or 0
        return code == 429 or 500 <= int(code) < 600
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError, OverflowError):
        return default


def analyze_image(
    path: str,
    api: str | None = None,
    model: str | None = None,
    prompt: str = PROMPT,
    timeout: int | None = None,
    retries: int | None = None,
    retry_delay: float = 0.4,
) -> dict:
    """返回 {"scene":..., "hazards":[...], "normal":bool, "summary":...}。

    未显式传参时按 KITCHEN_ENV（dev/qa/prod）取 model.api_base / model.model。
    retries：对断网/超时/429/5xx 做有界指数退避重试（默认 1 次）；4xx/坏响应
    不重试。最终失败仍按「判定失败/未知」返回，由 patrol 转人工。
    timeout/retries 未显式传入时读 KITCHEN_VLM_TIMEOUT / KITCHEN_VLM_RETRIES
    （默认 120s / 1 次，兼容既有调用；板端入口可收紧，避免上游挂起阻塞整轮巡检）。
    """
    if timeout is None:
        timeout = max(1, _env_int("KITCHEN_VLM_TIMEOUT", 120))
    else:
        timeout = max(1, int(timeout))
    if retries is None:
        retries = max(0, _env_int("KITCHEN_VLM_RETRIES", 1))
    api = settings.chat_completions_url(api or settings.model_endpoint(DEFAULT_API))
    model = model or settings.get("model.model", DEFAULT_MODEL)
    try:
        data_url = image_data_url(path)     # 红线：送模型前压到 max_side≤800（mimic 覆盖）
    except Exception as e:
        # 手机补拍文件被删/坏图：图像预处理异常也按「判定失败」返回结构化结果，
        # 不把 FileNotFoundError/UnidentifiedImageError 穿透给直接调用方。
        print(f"[kitchen] 视觉请求失败：{type(e).__name__}: {e}", file=sys.stderr)
        return {"scene": "", "hazards": [], "normal": False,
                "summary": f"判定失败（{type(e).__name__}）", "confidence": "未知"}
    body = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": data_url}},
                {"type": "text", "text": prompt},
            ],
        }],
        "max_tokens": 900,
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        api, data=json.dumps(body).encode(),
        headers=settings.api_headers(api),
    )
    # 网络层异常按「判定失败」处理（与 cooking._ask_vision 同口径；探针 D3）：
    # 交给 patrol 的 unknown-转人工降级，不把异常穿透到调用方。
    # 探针 M3：网关 HTTP 200 但 body 是错误对象/空 choices/message:null，
    # 旧实现 KeyError/IndexError/TypeError/AttributeError 直接穿透；一律按判定失败。
    attempts = 1 + _safe_retry_count(retries, 1)
    delay = _safe_delay(retry_delay, 0.4)
    last_err: Exception | None = None
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                out = json.load(resp)
            try:
                text = out["choices"][0]["message"]["content"]
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("响应 content 为空")
            except (KeyError, IndexError, TypeError) as e:
                raise ValueError(f"响应结构异常（{type(e).__name__}）") from e
            return parse_verdict(text)
        except Exception as e:  # noqa: BLE001 — 分类后决定重试或结构化降级
            last_err = e
            can_retry = (i < attempts - 1 and _retryable_error(e))
            if can_retry:
                backoff = min(2.0, delay * (2 ** i))
                if backoff > 0:
                    time.sleep(backoff)
                continue
            break
    e = last_err or RuntimeError("unknown")
    print(f"[kitchen] 视觉请求失败（{attempts} 次尝试内）：{type(e).__name__}: {e}",
          file=sys.stderr)
    return {"scene": "", "hazards": [], "normal": False,
            "summary": f"判定失败（{type(e).__name__}）", "confidence": "未知"}


def _normalize_verdict(d: dict) -> dict:
    """规整模型判定：类型漂移（O1）+ 语言漂移（M1）+ 字符串布尔（M2）。"""
    # 结构兜底：模型合法 JSON 但漏字段（如只回 hazards）时，调用方按约定
    # 始终拿到 scene/hazards/normal 三键，冒烟与巡检不因少键判「结构不完整」
    d["scene"] = "" if d.get("scene") is None else str(d.get("scene"))
    d.setdefault("normal", False)
    if not isinstance(d.get("summary"), str):
        d["summary"] = "" if d.get("summary") is None else str(d.get("summary"))
    # 布尔字段的字符串/数字写法：person_present:"false" 旧实现被 patrol 的
    # isinstance(bool) 挡回 normal，最终按「有人在」判 safe（探针 M2）
    if "person_present" in d:
        d["person_present"] = _norm_bool(d["person_present"])
    if "normal" in d:
        d["normal"] = _norm_bool(d["normal"])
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
        if isinstance(h.get("item"), str):
            h["item"] = h["item"].strip()
        repaired_item, repaired = repair_hazard_item(
            h.get("item", ""), h.get("evidence", ""), h.get("action", ""),
            d.get("summary", ""))
        if repaired:
            h["item"] = repaired_item
            h["item_repaired"] = True
        h["confidence"] = normalize_confidence(h.get("confidence", ""))
        if repaired and not h["item"]:
            # 只有占位词且无任何可用的画面依据：降为低分，绝不触发语音误报
            h["confidence"] = "低"
            h["score"] = 0.0
        else:
            h["score"] = _CONF_MAP.get(h.get("confidence", ""), 0.0)
    for a in d["appliances"]:
        a["confidence"] = normalize_confidence(a.get("confidence", ""))
        if isinstance(a.get("state"), str):
            a["state"] = a["state"].strip().lower()
        if a["name"] != "none":
            a["score"] = _CONF_MAP.get(a.get("confidence", ""), 0.0)
    return d


def _strip_json_decorations(text: str) -> str:
    """去掉代码围栏/中文引号，便于后续解析或修复。"""
    t = str(text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.I)
    t = re.sub(r"\s*```$", "", t)
    return (t.replace("“", '"').replace("”", '"')
             .replace("‘", "'").replace("’", "'"))


def _find_matching_bracket(s: str, start: int, open_ch: str, close_ch: str) -> int:
    """找与 s[start] 匹配的闭合括号；尊重字符串转义。找不到返回 -1。"""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _split_top_level_commas(s: str) -> list[str]:
    """按括号/字符串之外的逗号切分数组内部片段。"""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            cur.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            cur.append(ch)
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip() or parts:
        parts.append("".join(cur))
    return parts


def _repair_appliances_arrays(s: str) -> str:
    """修复弱模型常见畸形：appliances 数组里把 "none" 与 state/evidence 键值混排。

    例：`"appliances": ["none", "state": "unknown", "evidence": "...", "confidence": "低"]`
    → `"appliances": [{"name": "none", "state": "unknown", ...}]`。
    其它字段/结构保持原样；只改括号内容本身非法的数组。
    """
    key_re = re.compile(r'"appliances"\s*:\s*\[')
    out = s
    pos = 0
    while True:
        m = key_re.search(out, pos)
        if not m:
            break
        start = m.end() - 1
        end = _find_matching_bracket(out, start, "[", "]")
        if end < 0:
            pos = m.end()
            continue
        inner = out[start + 1:end]
        parts = _split_top_level_commas(inner)
        objs: list[str] = []
        fields: list[tuple[str, str]] = []
        pending_name: str | None = None
        malformed = False

        def _flush() -> None:
            nonlocal pending_name, fields
            if fields:
                name_lit = pending_name or '"none"'
                body = ", ".join(f'"{k}": {v}' for k, v in fields)
                objs.append("{" + f'"name": {name_lit}, ' + body + "}")
                pending_name = None
                fields = []

        for raw_part in parts:
            p = raw_part.strip()
            if not p:
                continue
            if p.startswith("{"):
                _flush()
                if pending_name is not None:
                    nm = pending_name.strip('"').lower()
                    if nm != "none":
                        objs.append("{" + f'"name": {pending_name}' + "}")
                    pending_name = None
                objs.append(p)
                continue
            kv = re.match(
                r'^\s*(?:"([^"]+)"|([A-Za-z_][\w-]*))\s*:\s*(.*?)\s*$',
                p, re.S)
            if kv:
                malformed = True
                key = kv.group(1) or kv.group(2)
                val = (kv.group(3) or "").strip().rstrip(",").strip()
                if not val:
                    val = '""'
                try:
                    json.loads(val)
                except Exception:
                    val = json.dumps(val, ensure_ascii=False)
                fields.append((key, val))
                continue
            # 裸字符串条目：前一个对象已结束则入列；否则记作当前器具名
            _flush()
            if pending_name is not None:
                if pending_name.strip('"').lower() != "none":
                    objs.append("{" + f'"name": {pending_name}' + "}")
                pending_name = None
            pending_name = p if p.startswith('"') else json.dumps(p, ensure_ascii=False)
        _flush()
        if pending_name is not None:
            if pending_name.strip('"').lower() != "none":
                objs.append("{" + f'"name": {pending_name}' + "}")
        if not malformed:
            pos = end + 1
            continue
        new_inner = "[" + ", ".join(objs) + "]"
        out = out[:start] + new_inner + out[end + 1:]
        pos = start + len(new_inner)
    return out


def _close_truncated_json(s: str) -> str:
    """尽量补全被 max_tokens 截断的 JSON（闭合字符串与括号）。"""
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack and stack[-1] == ch:
                stack.pop()
    if not stack and not in_str:
        return s
    out = s
    if in_str:
        out += '"'
    out = out.rstrip().rstrip(",")
    # 尾随冒号缺值：不补 null（否则该字段变 None 跳过默认语义），让严格解析
    # 失败后走 _salvage_verdict_fields 的字段级抢救。
    if out.rstrip().endswith(":"):
        return out.rstrip()
    return out + "".join(reversed(stack))


def _repair_verdict_json(text: str) -> str:
    """针对 VLM 判定输出的结构化修复（不改动完全无判定字段的垃圾输入）。"""
    s = _strip_json_decorations(text)
    s = _repair_appliances_arrays(s)
    # 常见尾逗号
    s = re.sub(r",\s*([}\]])", r"\1", s)
    # 未加引号的键（仅对象起始/逗号后）
    s = re.sub(r'([{,]\s*)([A-Za-z_][\w-]*)\s*:', r'\1"\2":', s)
    return _close_truncated_json(s)


def _extract_json_string_field(s: str, key: str) -> str | None:
    m = re.search(rf'"{re.escape(key)}"\s*:\s*"((?:[^"\\]|\\.)*)"', s, re.S)
    if not m:
        return None
    try:
        return json.loads('"' + m.group(1) + '"')
    except Exception:
        return m.group(1)


def _extract_json_bool_field(s: str, key: str) -> bool | None:
    m = re.search(rf'"{re.escape(key)}"\s*:\s*(true|false)\b', s, re.I)
    if not m:
        return None
    return m.group(1).lower() == "true"


def _extract_array_text(s: str, key: str) -> str | None:
    m = re.search(rf'"{re.escape(key)}"\s*:\s*\[', s)
    if not m:
        return None
    start = m.end() - 1
    end = _find_matching_bracket(s, start, "[", "]")
    if end < 0:
        return s[start:]
    return s[start:end + 1]


def _salvage_verdict_fields(text: str) -> dict | None:
    """严格解析与结构修复都失败时，按判定 schema 做字段级抢救。

    仅当至少识别出两个判定字段才返回（垃圾输入仍走原有「JSON 损坏/解析失败」，
    保持既有测试与日志口径）；救回的字段经过 _normalize_verdict 规整。
    """
    s = _strip_json_decorations(text)
    found: dict = {}
    scene = _extract_json_string_field(s, "scene")
    if scene is not None:
        found["scene"] = scene
    summary = _extract_json_string_field(s, "summary")
    if summary is not None:
        found["summary"] = summary
    for key in ("person_present", "normal"):
        val = _extract_json_bool_field(s, key)
        if val is not None:
            found[key] = val

    app_txt = _extract_array_text(s, "appliances")
    if app_txt is not None:
        wrapped = _repair_appliances_arrays(
            '"appliances": ' + _close_truncated_json(app_txt))
        app_fixed = wrapped.split(":", 1)[1].strip() if ":" in wrapped else app_txt
        repaired = _close_truncated_json(app_fixed)
        try:
            obj = json.loads(repaired)
            if isinstance(obj, list):
                found["appliances"] = obj
        except Exception:
            # 逐个对象抢救
            items = []
            idx = 0
            while True:
                j = repaired.find("{", idx)
                if j < 0:
                    break
                k = _find_matching_bracket(repaired, j, "{", "}")
                if k < 0:
                    break
                try:
                    it = json.loads(repaired[j:k + 1])
                    if isinstance(it, dict):
                        items.append(it)
                except Exception:
                    pass
                idx = k + 1
            if items:
                found["appliances"] = items

    haz_txt = _extract_array_text(s, "hazards")
    if haz_txt is not None:
        hazards: list[dict] = []
        idx = 0
        while True:
            j = haz_txt.find("{", idx)
            if j < 0:
                break
            k = _find_matching_bracket(haz_txt, j, "{", "}")
            block = haz_txt[j:k + 1] if k >= 0 else haz_txt[j:]
            if k >= 0:
                idx = k + 1
            else:
                idx = len(haz_txt)
            item = _extract_json_string_field(block, "item")
            ev = _extract_json_string_field(block, "evidence")
            act = _extract_json_string_field(block, "action")
            conf = _extract_json_string_field(block, "confidence")
            if item is not None or ev is not None:
                hazards.append({
                    "item": item or "",
                    "evidence": ev or "",
                    "action": act or "",
                    "confidence": conf or "低",
                })
        # 字符串数组条目
        if not hazards:
            inner = haz_txt.strip()[1:-1].strip()
            if inner:
                for m in re.finditer(r'"((?:[^"\\]|\\.)*)"', haz_txt):
                    try:
                        hazards.append({"item": json.loads('"' + m.group(1) + '"')})
                    except Exception:
                        pass
        found["hazards"] = hazards

    if len(found) < 2:
        return None
    if "normal" not in found:
        found["normal"] = not bool(found.get("hazards"))
    if "summary" not in found and found.get("normal"):
        found["summary"] = "画面未见明确异常。"
    return found


def parse_verdict(text: str) -> dict:
    """容错解析模型输出为结构化事件。"""
    text = "" if text is None else str(text)
    verdict_keys = {"scene", "appliances", "hazards", "normal",
                    "summary", "person_present"}
    m = re.search(r"\{.*\}", text, re.S)
    d = None
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                d = obj
        except json.JSONDecodeError:
            pass
    if d is None and m:
        # 探针 H6：弱模型常吐尾逗号（{"normal": true,}），灶台判「JSON 损坏」
        # 把清晰结论丢掉，而 cooking.parse_json_loose 能救同款输出——复用同一
        # 修复规则，避免两套解析器对同一模型时好时坏。
        # 但修复结果必须真的含判定字段：若答案 JSON 后面又跟了个无关对象
        #（如备注 {"foo":1}），parse_json_loose 会返回最后一个对象，不能把
        # 它当判定吞掉真正的 hazards/normal。
        try:
            from .cooking import parse_json_loose
            fixed = parse_json_loose(m.group(0))
            if isinstance(fixed, dict) and fixed and (verdict_keys & set(fixed)):
                d = fixed
        except Exception:
            pass
    if d is None:
        # 结构修复：弱模型常见 appliances 数组把 "none" 与 state/evidence 混排
        #（真实板端 2026-12-26：_raw 见 data/events.jsonl），严格 JSON 与
        # parse_json_loose 都失败，但语义完整可救——修括号/键引号/尾逗号/截断。
        starts = []
        if m:
            starts.append(m.group(0))
        first_brace = text.find("{")
        if first_brace >= 0:
            starts.append(text[first_brace:])
        for cand in starts:
            repaired = _repair_verdict_json(cand)
            obj = None
            try:
                obj = json.loads(repaired)
            except Exception:
                try:
                    from .cooking import parse_json_loose
                    obj = parse_json_loose(repaired)
                except Exception:
                    obj = None
            if isinstance(obj, dict) and (verdict_keys & set(obj)):
                d = obj
                break
    if d is None:
        # 贪婪匹配失败（两段 JSON 夹解释文字等）：扫描所有严格 JSON 对象，
        # 取含判定字段的最后一个（答案通常在复述之后）（探针 M2）
        cands = _json_objects(text)
        if cands:
            picked = [o for o in cands if verdict_keys & set(o)]
            d = picked[-1] if picked else cands[-1]
    if d is None:
        # 字段级抢救：保留可识别的判定字段，不让结构性畸形变成 unknown 告警；
        # 完全无判定字段的垃圾输入仍走原失败口径（JSON 损坏/解析失败）。
        salvaged = _salvage_verdict_fields(text)
        if salvaged is not None:
            return _normalize_verdict(salvaged)
        has_obj = bool(m) or ("{" in text)
        if has_obj:
            return {"scene": "", "hazards": [], "normal": False,
                    "summary": "JSON 损坏", "confidence": "未知",
                    "_raw": text[:200]}
        return {"scene": "", "hazards": [], "normal": False,
                "summary": "解析失败", "confidence": "未知",
                "_raw": text[:200]}
    return _normalize_verdict(d)


if __name__ == "__main__":
    import sys
    print(json.dumps(analyze_image(sys.argv[1]), ensure_ascii=False, indent=2))
