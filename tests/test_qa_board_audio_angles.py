"""QA 模式 · 松果CAM 真板声学六角度全链路测试（Mac 扬声器 → 板端麦克风）。

仅显式开启时运行，不影响普通 pytest：
    KITCHEN_ENV=qa KITCHEN_QA_BOARD_TEST=1 \
      /opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest \
      tests/test_qa_board_audio_angles.py -q -s

覆盖六个角度：场景 / 故事 / 用户旅程 / 用户时序 / 系统时序 / 厨房时序。
每个用例：
  - 用 Mac mini Speakers 播放 say 生成的人声（显式 sounddevice 设备，不走 ToDesk 默认输出），
    记录每次人声的 start/end 时间戳、文本、wav 与角色（命令 / 播报中抢话尝试）；
  - 通过 SSH `tail -F` 实时读取板端 `qa_trace.jsonl`（UI 屏态、ASR 文本、分支流、
    播报入队/开始/结束与时长、UI 语义事件）；
  - 实时对账：ASR 未收到 / 识别串词 / 与播报重叠 → 归类为测试侧或 ASR 侧问题；
    已识别但未走进预期分支 / 播报缺失或失败 → 判为 ZaoLing 逻辑或 TTS 问题并立即失败；
  - 逐例输出 audit.json / timeline.jsonl / inputs/*.wav，运行级输出
    user_voice_log.jsonl 与 SUMMARY.md/json（目录 scratch/qa_board_angles_audit/<run_id>/）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# 复用本机语音 venv 的 sounddevice/soundfile（与 dev 声学测试同一套设备栈）
_VENV_SITE = Path("/Users/jace/code/ai/voice-venv/lib/python3.12/site-packages")
if _VENV_SITE.is_dir():
    import sys
    if str(_VENV_SITE) not in sys.path:
        sys.path.append(str(_VENV_SITE))
TRACE_PATH = "/maixapp/zaoling/data/qa_trace.jsonl"
BOARD_HOST = os.environ.get("KITCHEN_QA_BOARD_HOST", "camai")
SPEAKER = os.environ.get("KITCHEN_QA_PLAYBACK_DEVICE", "Mac mini Speakers")
VOICE = os.environ.get("KITCHEN_QA_SAY_VOICE", "Tingting")
SAY_RATE = int(os.environ.get("KITCHEN_QA_SAY_RATE", "170"))
AUDIT_ROOT = ROOT / "scratch" / "qa_board_angles_audit"

pytestmark = pytest.mark.skipif(
    os.environ.get("KITCHEN_QA_BOARD_TEST") != "1"
    or os.environ.get("KITCHEN_ENV") != "qa",
    reason="真板 QA 声学测试：需 KITCHEN_ENV=qa KITCHEN_QA_BOARD_TEST=1",
)


def _norm(text: str) -> str:
    return re.sub(r"[\s，。！？!?、,.；;：:「」“”\"'（）()]", "",
                  str(text or "")).lower()


def _tokens_any(text: str, tokens) -> bool:
    t = _norm(text)
    return any(_norm(tok) in t for tok in tokens)


def _tokens_all(text: str, tokens) -> bool:
    t = _norm(text)
    return all(_norm(tok) in t for tok in tokens)


class HarnessError(AssertionError):
    def __init__(self, category: str, message: str, detail=None):
        super().__init__(f"[{category}] {message}")
        self.category = category
        self.message = message
        self.detail = detail or {}


class BoardTail:
    """实时读取板端 qa_trace.jsonl 的 SSH tail 线程。"""

    def __init__(self, host: str):
        self.host = host
        self._lines: list[dict] = []
        self._lock = threading.Lock()
        self._proc = None
        self._thread = None
        self._stop = threading.Event()
        self._last_rx = 0.0

    def start(self):
        self._proc = subprocess.Popen(
            ["ssh", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5",
             self.host, f"tail -n 300 -F {TRACE_PATH}"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1)
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()
        deadline = time.time() + 8
        while time.time() < deadline:
            if self.snapshot():
                return
            time.sleep(0.1)
        raise HarnessError("test_side_board_trace", "板端 qa_trace.jsonl 无输出（SSH tail 不可用）")

    def _reader(self):
        try:
            for raw in self._proc.stdout:
                if self._stop.is_set():
                    break
                raw = raw.strip()
                if not raw.startswith("{"):
                    continue
                try:
                    rec = json.loads(raw)
                except Exception:
                    continue
                rec["_rx"] = time.time()
                with self._lock:
                    self._lines.append(rec)
                    self._last_rx = time.time()
        except Exception:
            pass

    def stop(self):
        self._stop.set()
        try:
            if self._proc:
                self._proc.terminate()
        except Exception:
            pass

    def snapshot(self) -> list[dict]:
        with self._lock:
            return list(self._lines)

    def cursor(self) -> int:
        with self._lock:
            return len(self._lines)

    def since(self, idx: int) -> list[dict]:
        with self._lock:
            return list(self._lines[idx:])

    def latest_screen(self) -> dict:
        for rec in reversed(self.snapshot()):
            if rec.get("kind") == "ui.screen":
                return rec
        return {}

    def wait(self, idx: int, pred, timeout: float):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for rec in self.since(idx):
                if pred(rec):
                    return rec
            time.sleep(0.05)
        return None

    def tts_intervals_since(self, idx: int) -> list[tuple[dict, dict | None]]:
        active: list[dict] = []
        out: list[tuple[dict, dict | None]] = []
        for rec in self.since(idx):
            if rec.get("kind") == "voice.out.start":
                active.append(rec)
            elif rec.get("kind") == "voice.out.end":
                start = active.pop(0) if active else None
                out.append((start, rec))
        for start in active:
            out.append((start, None))
        return out

    def tts_active(self) -> bool:
        active = 0
        pending_enq = 0
        for rec in self.snapshot():
            k = rec.get("kind")
            if k == "voice.out.enqueue":
                pending_enq += 1
            elif k == "voice.out.start":
                active += 1
                pending_enq = max(0, pending_enq - 1)
            elif k == "voice.out.end":
                active = max(0, active - 1)
        if active > 0:
            return True
        # 入队后尚未 start（锁/合成等待）也算忙；刚入队 3s 内继续等
        if pending_enq > 0 and time.time() - self._last_event_ts() < 3.0:
            return True
        return False

    def _last_event_ts(self) -> float:
        snap = self.snapshot()
        return float(snap[-1].get("ts", 0)) if snap else 0.0


def _rec_matches(rec: dict, spec) -> bool:
    if callable(spec):
        return bool(spec(rec))
    kind, kv = spec
    if rec.get("kind") != kind:
        return False
    for k, v in (kv or {}).items():
        got = rec.get(k)
        if callable(v):
            if not v(got):
                return False
        elif isinstance(v, (list, tuple, set)):
            if got not in v:
                return False
        elif got != v:
            return False
    return True


class Case:
    def __init__(self, harness: "QAHarness", case_id: str, title: str, angle: str):
        self.h = harness
        self.case_id = case_id
        self.title = title
        self.angle = angle
        self.dir = harness.run_dir / case_id
        self.input_dir = self.dir / "inputs"
        self.input_dir.mkdir(parents=True, exist_ok=True)
        self.cursor0 = 0
        self.utterances: list[dict] = []
        self.checks: list[dict] = []
        self.classifications: list[dict] = []
        self.harness_events: list[dict] = []
        self.t0 = 0.0
        self.t1 = 0.0
        self.error: HarnessError | None = None
        self._utt_n = 0
        self._in_preflight = False

    def _h_event(self, kind: str, **fields):
        rec = {"ts": round(time.time(), 3), "kind": kind, **fields}
        self.harness_events.append(rec)
        return rec

    def note(self, kind: str, **fields):
        rec = self._h_event(kind, **fields)
        self.h._global_event(self.case_id, rec)
        print(f"[{self.case_id}] {kind} {json.dumps(fields, ensure_ascii=False)}", flush=True)

    def check(self, name: str, ok: bool, category: str = "zaoling_logic", detail=None):
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        self.note("assertion", name=name, ok=bool(ok), detail=detail)
        if not ok:
            raise HarnessError(category, f"断言失败：{name}", detail)

    def classify(self, label: str, **detail):
        rec = self._h_event("classification", label=label, **detail)
        self.classifications.append(rec)
        self.h._global_event(self.case_id, rec)
        print(f"[{self.case_id}] CLASSIFY {label} {json.dumps(detail, ensure_ascii=False)}",
              flush=True)

    # ---- Mac 扬声器人声播放 ------------------------------------------------
    def _play_say(self, text: str, *, role: str = "command", attempt: int = 1,
                  note: str = "") -> dict:
        import sounddevice as sd
        import soundfile as sf
        self._utt_n += 1
        uid = f"u{self._utt_n:02d}"
        aiff = self.input_dir / f"{uid}.aiff"
        wav = self.input_dir / f"{uid}.wav"
        subprocess.run(
            ["say", "-v", VOICE, "-r", str(SAY_RATE), "-o", str(aiff), text],
            check=True, timeout=20)
        subprocess.run(
            ["afconvert", "-f", "WAVE", "-d", "LEI16@48000", "-c", "1",
             str(aiff), str(wav)], check=True, timeout=20)
        try:
            aiff.unlink()
        except Exception:
            pass
        data, sr = sf.read(str(wav), dtype="float32")
        t0 = time.time()
        try:
            sd.play(data, sr, device=SPEAKER, blocking=True)
        except Exception as exc:  # noqa: BLE001
            raise HarnessError("test_side_mac_speaker",
                               f"Mac 扬声器播放失败（{SPEAKER}）：{exc}") from exc
        t1 = time.time()
        self.h.voice_windows.append((t0, t1))
        utt = {
            "case": self.case_id, "utt_id": uid, "role": role,
            "text": text, "attempt": attempt, "note": note,
            "start_ts": round(t0, 3), "end_ts": round(t1, 3),
            "duration": round(t1 - t0, 3),
            "device": SPEAKER, "voice": VOICE, "wav": str(wav),
        }
        self.utterances.append(utt)
        self.h.append_voice_log(utt)
        self.note("user_voice", **utt)
        print(f"[{self.case_id}] MAC {role} {uid} “{text}” "
              f"{t0:.3f}-{t1:.3f} ({t1 - t0:.2f}s)", flush=True)
        return utt

    # ---- 等待/对账原语 ----------------------------------------------------
    def wait_idle(self, timeout: float = 90.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.h.tail.tts_active():
                last = self.h.tail._last_event_ts()
                if time.time() - max(last, time.time() - 0.45) >= 0.38:
                    return
            time.sleep(0.08)
        raise HarnessError("zaoling_tts", f"等待板端播报空闲超时 {timeout}s（voice.out 未闭环）")

    def wait_tts_end_after(self, start_rec: dict, timeout: float = 95.0) -> dict:
        end = self.h.tail.wait(
            0,
            lambda r: (r.get("kind") == "voice.out.end"
                       and int(r.get("seq", 0)) > int(start_rec.get("seq", 0))
                       and str(r.get("text", "")) == str(start_rec.get("text", ""))),
            timeout)
        if end is None:
            raise HarnessError("zaoling_tts", "播报开始但未收到 voice.out.end（TTS 未结束）",
                               {"start": start_rec})
        return end

    def _input_matches(self, text: str, expect_any) -> bool:
        if not expect_any:
            return True
        return _tokens_any(text, expect_any)

    def _last_activity_ts(self) -> float:
        """板端最后一次「用户活动/TTS 结束」时间（用于估算是否快进入 dim/sleep）。"""
        for r in reversed(self.h.tail.snapshot()):
            k = r.get("kind")
            if k in ("voice.input", "voice.out.end"):
                return float(r.get("ts") or 0)
        return 0.0

    def _is_awake(self) -> bool:
        scr = self.h.tail.latest_screen()
        if scr.get("power") != "active":
            return False
        return (time.time() - self._last_activity_ts()) < 8.0

    def _extraneous_asr_near(self, start_ts: float, end_ts: float,
                             exclude_seq=None) -> list[dict]:
        """找出测试人声窗口附近、不是本次播放产生的板端 ASR（背景音频/他人说话）。"""
        out = []
        for r in self.h.tail.snapshot():
            if r.get("kind") != "voice.input":
                continue
            if exclude_seq is not None and r.get("seq") == exclude_seq:
                continue
            ts = float(r.get("ts") or 0)
            if start_ts - 3.0 <= ts <= end_ts + 5.0:
                out.append(r)
        return out

    def wait_for_quiet(self, quiet_sec: float = 2.0, max_wait: float = 12.0) -> None:
        """播放前确认环境音已静音：背景视频/人声会污染 ASR，不能算成 ZaoLing 缺陷。"""
        deadline = time.time() + max_wait
        while True:
            now = time.time()
            noise = []
            for r in self.h.tail.snapshot():
                if r.get("kind") != "voice.input":
                    continue
                ts = float(r.get("ts") or 0)
                if ts < now - 12.0:
                    continue
                if any(a - 1.8 <= ts <= b + 1.8
                       for a, b in self.h.voice_windows):
                    continue
                noise.append(r)
            if not noise:
                return
            last = max(float(r.get("ts") or 0) for r in noise)
            if now - last >= quiet_sec:
                return
            if now >= deadline:
                samples = [str(r.get("text") or "") for r in noise[-6:]]
                self.classify("test_ambient_audio_interference",
                              reason="等待环境静音超时", samples=samples)
                raise HarnessError(
                    "test_ambient_audio_interference",
                    f"检测到持续背景音频/环境人声，等待 {max_wait}s 未静音",
                    {"samples": samples})
            time.sleep(0.15)

    def ensure_awake(self) -> None:
        """空闲久了板端会 dim/sleep，常驻监听只认模式口令；先发当前页模式口令刷新活跃态。"""
        if self._in_preflight:
            return
        self.wait_idle()
        if self._is_awake():
            return
        scr = self.h.tail.latest_screen()
        page = scr.get("page") or "patrol"
        phrase = "巡检模式" if page == "patrol" else "烹饪模式"
        self._in_preflight = True
        try:
            self.perform(phrase,
                         expect_any=["巡检"] if page == "patrol" else ["烹饪", "菜谱"],
                         expect_branch=("flow.branch", {"branch": "mode_switch",
                                                        "target": page}),
                         expect_tts=True, allow_retry=2, role="wake")
        finally:
            self._in_preflight = False

    def perform(self, text: str, *, expect_any=None, expect_branch=None,
                expect_tts=True, tts_any=None, tts_all=None,
                branch_timeout: float = 7.0, asr_timeout: float = 6.0,
                tts_start_timeout: float = 12.0, tts_end_timeout: float = 95.0,
                allow_retry: int = 2, role: str = "command",
                settle_after: float = 0.0) -> dict:
        """播放一句人声并实时对账；返回 {input, branch, tts_start, tts_end, screen}。"""
        if not self._in_preflight:
            self.ensure_awake()
        self.wait_idle()
        last_error: HarnessError | None = None
        for attempt in range(1, allow_retry + 2):
            self.wait_for_quiet()
            cursor = self.h.tail.cursor()
            u = self._play_say(text, role=role, attempt=attempt)
            # 1) 等 ASR 文本（可能因 3.5s 重叠窗先出一段残句，等满窗口找匹配）
            deadline = time.time() + (u["end_ts"] - u["start_ts"]) + asr_timeout
            matched_in = None
            candidates = []
            while time.time() < deadline:
                ins = [r for r in self.h.tail.since(cursor)
                       if r.get("kind") == "voice.input"]
                if ins:
                    candidates = ins
                    for r in ins:
                        if self._input_matches(str(r.get("text", "")), expect_any):
                            matched_in = r
                            break
                    if matched_in:
                        break
                time.sleep(0.08)
            if matched_in is None:
                # 检查这段人声是否与板端播报重叠（用户说早了 / 测试侧时序）
                overlaps = []
                for start, end in self.h.tail.tts_intervals_since(cursor):
                    if not start:
                        continue
                    end_ts = float((end or {}).get("ts", time.time() + 100))
                    if float(start.get("ts", 0)) <= u["end_ts"] and end_ts >= u["start_ts"]:
                        overlaps.append({"start": start.get("seq"),
                                         "start_ts": start.get("ts"),
                                         "end_ts": (end or {}).get("ts")})
                if overlaps:
                    self.classify("test_user_too_early_lost_under_tts",
                                  text=text, overlap=overlaps,
                                  reason="人声与板端 TTS 重叠：常驻监听在 TTS 期间被 pause，"
                                         "属测试侧时序或已知播报互斥，不是 ZaoLing 分支错误")
                    last_error = HarnessError(
                        "user_said_too_early",
                        f"“{text}”与板端 TTS 播报重叠，未被常驻监听采集", {"overlap": overlaps})
                elif candidates:
                    got = [str(c.get("text", "")) for c in candidates]
                    self.classify("asr_misrecognized", expected=text, heard=got)
                    last_error = HarnessError(
                        "asr_misrecognized", f"ASR 识别为 {got}（期望 {text!r}）",
                        {"heard": got, "expected": text})
                else:
                    self.classify("mac_speaker_or_mic_no_asr", expected=text,
                                  device=SPEAKER)
                    last_error = HarnessError(
                        "mac_speaker_test_ineffective",
                        f"Mac 扬声器已播放“{text}”，但板端未收到任何 ASR 文本",
                        {"device": SPEAKER, "wav": u["wav"]})
                if attempt <= allow_retry:
                    self.wait_idle()
                    time.sleep(0.8)
                    continue
                raise last_error
            in_idx = self._index_of(matched_in)
            # 2) 等分支事件（实时 fail-fast：识别到了但分支缺失/错误）
            if expect_branch is not None:
                specs = expect_branch if isinstance(expect_branch, list) else [expect_branch]
                branch = None
                deadline = time.time() + branch_timeout
                while time.time() < deadline:
                    for rec in self.h.tail.snapshot()[in_idx + 1:]:
                        if any(_rec_matches(rec, sp) for sp in specs):
                            branch = rec
                            break
                    if branch:
                        break
                    time.sleep(0.06)
                if branch is None:
                    after = self.h.tail.snapshot()[in_idx + 1:]
                    summary = [
                        {k: r.get(k) for k in ("kind", "branch", "event", "outcome",
                                               "target", "text", "reason")
                         if r.get(k) is not None}
                        for r in after[:35]
                    ]
                    asleep = any(r.get("kind") == "flow.branch"
                                 and r.get("branch") == "ignored_asleep" for r in after)
                    if asleep:
                        heard = str(matched_in.get("text") or "")
                        nearby = self._extraneous_asr_near(
                            u["start_ts"], u["end_ts"],
                            exclude_seq=matched_in.get("seq"))
                        polluted = bool(nearby) or (_norm(heard) != _norm(text))
                        if polluted:
                            extra = [str(r.get("text") or "") for r in nearby[-5:]]
                            self.classify("test_ambient_audio_interference",
                                          text=text, heard=heard, nearby_asr=extra,
                                          reason="板端 ASR 混入环境音/背景人声，"
                                                 "口令被带噪句子包裹而落入睡眠门控")
                            last_error = HarnessError(
                                "test_ambient_audio_interference",
                                f"“{text}”被环境音频污染为“{heard}”，落入 asleep 门控",
                                {"heard": heard, "nearby_asr": extra})
                        else:
                            self.classify("test_protocol_asleep", text=text)
                            last_error = HarnessError(
                                "test_protocol_asleep",
                                f"“{text}”在板端息屏/睡眠态被忽略（测试未先唤醒）", summary)
                        if attempt <= allow_retry:
                            self.wait_idle()
                            self.wait_for_quiet()
                            continue
                        raise last_error
                    self.classify("zaoling_wrong_branch", text=text,
                                  heard=matched_in.get("text"), expected=str(specs))
                    raise HarnessError(
                        "zaoling_logic",
                        f"板端已识别“{matched_in.get('text')}”，但未进入预期分支", summary)
            else:
                branch = None
            # 3) 播报对账
            tts_start = tts_end = None
            if expect_tts:
                deadline = time.time() + tts_start_timeout
                while time.time() < deadline:
                    starts = [r for r in self.h.tail.snapshot()[in_idx + 1:]
                              if r.get("kind") == "voice.out.start"]
                    for r in starts:
                        txt = str(r.get("text", ""))
                        if tts_any and not _tokens_any(txt, tts_any):
                            continue
                        if tts_all and not _tokens_all(txt, tts_all):
                            continue
                        tts_start = r
                        break
                    if tts_start:
                        break
                    time.sleep(0.08)
                if tts_start is None:
                    self.classify("zaoling_tts_missing", text=text,
                                  heard=matched_in.get("text"))
                    raise HarnessError(
                        "zaoling_tts",
                        f"“{matched_in.get('text')}”已进入分支，但未出现预期语音播报",
                        {"tts_any": tts_any, "tts_all": tts_all})
                tts_end = self.wait_tts_end_after(tts_start, tts_end_timeout)
                if tts_end.get("ok") is False:
                    self.classify("zaoling_tts_playback_failed", text=text,
                                  start=tts_start.get("seq"), end=tts_end.get("seq"))
                    raise HarnessError(
                        "zaoling_tts", "板端播报 voice.out.end ok=false（aplay/VoxCPM2 失败）",
                        {"start": tts_start, "end": tts_end})
            elif branch is not None and expect_tts is False:
                # 明确不该播报的分支（巡检闲聊/暂停）：给一个短观察窗确认无 TTS
                time.sleep(1.0)
                spurious = [r for r in self.h.tail.snapshot()[in_idx + 1:]
                            if r.get("kind") == "voice.out.start"]
                if spurious:
                    self.classify("zaoling_unexpected_tts", text=text,
                                  tts=[r.get("text") for r in spurious[:3]])
                    raise HarnessError(
                        "zaoling_logic",
                        f"“{matched_in.get('text')}”不该播报，但板端出现了 TTS",
                        {"spurious": [r.get("text") for r in spurious[:3]]})
            scr = self.h.tail.latest_screen()
            res = {"input": matched_in, "branch": branch, "tts_start": tts_start,
                   "tts_end": tts_end, "screen": scr, "utterance": u}
            if settle_after > 0:
                time.sleep(settle_after)
            return res
        raise last_error or HarnessError("zaoling_logic", f"“{text}”未完成")

    def _index_of(self, rec: dict) -> int:
        for i, r in enumerate(self.h.tail.snapshot()):
            if r.get("seq") == rec.get("seq") and r.get("kind") == rec.get("kind") \
                    and r.get("ts") == rec.get("ts"):
                return i
        # 退化：用 seq 匹配
        for i, r in enumerate(self.h.tail.snapshot()):
            if r.get("seq") == rec.get("seq"):
                return i
        return max(0, self.h.tail.cursor() - 1)

    # ---- 状态准备辅助 ------------------------------------------------------
    def ensure_patrol(self) -> dict:
        self.ensure_awake()
        scr = self.h.tail.latest_screen()
        if scr.get("page") == "patrol":
            return scr
        self.perform("巡检模式", expect_any=["巡检"], expect_branch=(
            "flow.branch", {"branch": "mode_switch", "target": "patrol"}),
            expect_tts=True, tts_any=["巡检"])
        scr = self.h.tail.latest_screen()
        self.check("巡检模式后 UI 在巡检页", scr.get("page") == "patrol",
                   category="zaoling_logic", detail={"page": scr.get("page")})
        return scr

    def ensure_recipe(self) -> dict:
        self.ensure_awake()
        scr = self.h.tail.latest_screen()
        if scr.get("page") == "recipe":
            return scr
        self.perform("烹饪模式", expect_any=["烹饪", "菜谱"],
                     expect_branch=("flow.branch", {
                         "branch": "mode_switch", "target": "recipe"}),
                     expect_tts=True)
        scr = self.h.tail.latest_screen()
        if scr.get("page") != "recipe":
            scr = self.h.tail.wait(0, lambda r: r.get("kind") == "ui.screen"
                                   and r.get("page") == "recipe", 2.0) or scr
        self.check("烹饪模式后 UI 在菜谱/烹饪页", scr.get("page") == "recipe",
                   category="zaoling_logic", detail={"page": scr.get("page")})
        return scr

    def _screen_cook(self) -> dict:
        scr = self.h.tail.latest_screen()
        total = int(scr.get("cook_total") or 0)
        idx = int(scr.get("cook_idx") or 0)
        name = str(scr.get("cook_name") or "")
        step_txt = str(scr.get("cook_step") or "")
        done = ("做好了" in step_txt) or ("开饭" in str(scr.get("recipe_status") or ""))
        return {"screen": scr, "total": total, "idx": idx, "name": name,
                "step": step_txt, "done": done,
                "active": bool(name and total and idx >= 1 and not done)}

    def _recipe_restart(self, why: str) -> None:
        self.perform("从头开始", expect_any=["从头开始", "重来", "重新"],
                     expect_branch=("flow.branch", {
                         "branch": "recipe_voice", "outcome": "resume_restart"}),
                     expect_tts=None, allow_retry=2, role="command")
        # 从头开始通常无 TTS；若带冲突提醒则等播完
        end = time.time() + 20
        while time.time() < end and self.h.tail.tts_active():
            time.sleep(0.1)
        self.wait_idle()

    def ensure_cooking(self, need_next_steps: int = 1) -> dict:
        """进入活跃做菜态，并保证剩余步数足够 need_next_steps 次「下一步」。"""
        self.ensure_recipe()
        tried_resume = False
        for _ in range(5):
            st = self._screen_cook()
            if st["active"] and (need_next_steps <= 0
                                 or st["idx"] <= st["total"] - need_next_steps):
                return st["screen"]
            if st["active"]:
                # 剩余步数不够：显式从头开始
                self._recipe_restart("remaining steps insufficient")
                continue
            scr = st["screen"]
            status = str(scr.get("recipe_status") or "")
            # 当前没有活跃做菜：仅在板端可能存在续做记录时才试「继续做」
            if not tried_resume and not st["done"]:
                tried_resume = True
                no_offer_hint = ("没有" in status
                                 and any(k in status for k in ("续做", "上次", "没做完")))
                if not no_offer_hint:
                    try:
                        self.perform("继续做", expect_any=["继续做"],
                                     expect_branch=("flow.branch", {
                                         "branch": "recipe_voice", "outcome": "resume"}),
                                     expect_tts=None, allow_retry=1)
                        end = time.time() + 25
                        while time.time() < end and self.h.tail.tts_active():
                            time.sleep(0.1)
                        self.wait_idle()
                        continue
                    except HarnessError:
                        pass
            # 已做完 / 无续做：若有菜名则从头开始
            if st["name"]:
                self._recipe_restart("restart after done/no offer")
                continue
            # 新会话/重启后推荐态：直接选第一道菜开做（与点「开始教学」等价）
            if scr.get("dishes"):
                try:
                    self.perform("第一个", expect_any=["第一个"],
                                 expect_branch=("flow.branch", {
                                     "branch": "recipe_voice", "outcome": "cook"}),
                                 expect_tts=None, allow_retry=1)
                    end = time.time() + 12
                    while time.time() < end and not self._screen_cook()["active"]:
                        time.sleep(0.1)
                    end = time.time() + 25
                    while time.time() < end and self.h.tail.tts_active():
                        time.sleep(0.1)
                    self.wait_idle()
                    continue
                except HarnessError:
                    pass
            # 没有推荐菜：先让板端推荐一次（今天吃什么）
            try:
                self.perform("今天吃什么", expect_any=["今天吃什么", "吃什么"],
                             expect_tts=None, allow_retry=1)
                end = time.time() + 25
                while time.time() < end and self.h.tail.tts_active():
                    time.sleep(0.1)
                self.wait_idle()
                continue
            except HarnessError:
                pass
            raise HarnessError(
                "board_state", "无法进入做菜态（无活跃 cook、无续做且无法选菜开做）",
                {"screen": st["screen"]})
        raise HarnessError(
            "board_state", f"ensure_cooking 未达到所需步数（need_next_steps={need_next_steps}）",
            {"screen": self.h.tail.latest_screen()})

    # ---- 上下文管理 --------------------------------------------------------
    def __enter__(self):
        self.cursor0 = self.h.tail.cursor()
        self.t0 = time.time()
        self.h.case = self
        print(f"\n=== [{self.case_id}] {self.title} · 角度：{self.angle} ===", flush=True)
        return self

    def __exit__(self, exc_type, exc, tb):
        self.t1 = time.time()
        if isinstance(exc, HarnessError):
            self.error = exc
        elif exc is not None:
            self.error = HarnessError("unknown", f"{exc_type.__name__}: {exc}")
        board_events = self.h.tail.since(self.cursor0)
        status = "passed" if self.error is None and exc is None else "failed"
        audit = {
            "case": self.case_id, "title": self.title, "angle": self.angle,
            "status": status,
            "started_at": datetime.fromtimestamp(self.t0).isoformat(timespec="milliseconds"),
            "ended_at": datetime.fromtimestamp(self.t1).isoformat(timespec="milliseconds"),
            "elapsed_sec": round(self.t1 - self.t0, 2),
            "failure_category": self.error.category if self.error else "",
            "failure_message": self.error.message if self.error else "",
            "failure_detail": self.error.detail if self.error else {},
            "utterances_mac_speaker": self.utterances,
            "checks": self.checks,
            "classifications": self.classifications,
            "board_events": board_events,
        }
        (self.dir / "audit.json").write_text(
            json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        (self.dir / "board_trace.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in board_events),
            encoding="utf-8")
        # 合并时间线：Mac 人声 + harness 事件 + 板端事件
        timeline = []
        for u in self.utterances:
            timeline.append({"ts": u["start_ts"], "source": "mac_speaker",
                             **{k: v for k, v in u.items() if k != "start_ts"}})
        for e in self.harness_events:
            timeline.append({"ts": e["ts"], "source": "harness", **e})
        for b in board_events:
            timeline.append({"ts": b.get("ts"), "source": "zaoling", **b})
        timeline.sort(key=lambda r: float(r.get("ts") or 0))
        (self.dir / "timeline.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in timeline),
            encoding="utf-8")
        summary = {
            "case": self.case_id, "title": self.title, "angle": self.angle,
            "status": status, "elapsed_sec": round(self.t1 - self.t0, 2),
            "failure_category": audit["failure_category"],
            "failure_message": audit["failure_message"],
            "utterances": len(self.utterances),
            "checks_ok": sum(1 for c in self.checks if c["ok"]),
            "checks_total": len(self.checks),
            "classifications": [c["label"] for c in self.classifications],
        }
        self.h.case = None
        self.h.results.append(summary)
        print(f"=== [{self.case_id}] {status.upper()} {summary['elapsed_sec']}s "
              f"{audit['failure_category']} {audit['failure_message']}".strip(), flush=True)
        return False


class QAHarness:
    def __init__(self):
        self.run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_dir = AUDIT_ROOT / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.voice_log = self.run_dir / "user_voice_log.jsonl"
        self.global_log = self.run_dir / "events.jsonl"
        self.case: Case | None = None
        self.results: list[dict] = []
        self._lock = threading.Lock()
        self.tail = BoardTail(BOARD_HOST)
        self.voice_windows: list[tuple[float, float]] = []

    def start(self):
        self.tail.start()
        self.tail.wait(0, lambda r: r.get("kind") == "ui.screen", 5.0)

    def append_voice_log(self, utt: dict):
        with self._lock:
            with self.voice_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(utt, ensure_ascii=False) + "\n")

    def _global_event(self, case_id: str, rec: dict):
        with self._lock:
            with self.global_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"case": case_id, **rec}, ensure_ascii=False) + "\n")

    def close(self):
        self.tail.stop()
        summary = {
            "run_id": self.run_id,
            "started_finished": datetime.now().isoformat(timespec="seconds"),
            "speaker_device": SPEAKER,
            "board_host": BOARD_HOST,
            "trace_path": TRACE_PATH,
            "cases": self.results,
            "passed": sum(1 for r in self.results if r["status"] == "passed"),
            "failed": sum(1 for r in self.results if r["status"] != "passed"),
        }
        (self.run_dir / "SUMMARY.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = [
            f"# QA 真板声学六角度测试 · {self.run_id}", "",
            f"- Mac 扬声器：`{SPEAKER}`（say `{VOICE}` @ {SAY_RATE}）",
            f"- 板端：`{BOARD_HOST}` · trace：`{TRACE_PATH}`",
            f"- 结果：{summary['passed']} passed / {summary['failed']} failed / "
            f"{len(self.results)} cases", "",
            "| 用例 | 角度 | 结果 | 耗时 | 失败归类 | 说明 |",
            "|---|---|---|---|---|---|",
        ]
        for r in self.results:
            lines.append(
                f"| {r['case']} {r['title']} | {r['angle']} | {r['status']} | "
                f"{r['elapsed_sec']}s | {r['failure_category']} | "
                f"{r['failure_message'][:80]} |")
        lines += ["", "## 逐例文件", ""]
        for r in self.results:
            lines.append(f"- `{r['case']}/audit.json` · `timeline.jsonl` · "
                         f"`inputs/*.wav` — {r['title']}")
        lines += ["", "## 运行级日志", "", "- `user_voice_log.jsonl`："
                  "Mac 扬声器每次人声 start/end 时间戳、文本、设备、wav",
                  "- `events.jsonl`：断言/分类/人声事件总流水", ""]
        (self.run_dir / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")
        print(f"\nAUDIT_DIR {self.run_dir}", flush=True)


@pytest.fixture(scope="module")
def harness():
    h = QAHarness()
    h.start()
    try:
        yield h
    finally:
        h.close()


@pytest.fixture(scope="module")
def h(harness):
    return harness


# ===========================================================================
# Q1 · 场景：巡检页环境闲聊严格静默，模式口令进入烹饪页且有播报/菜单
# ===========================================================================
def test_q1_scene_patrol_silent_then_mode_enter_recipe(harness):
    with Case(harness, "Q1", "巡检页闲聊静默 + 模式口令进入烹饪", "场景/故事") as c:
        c.ensure_patrol()
        c.note("phase", name="patrol_ambient_chat")
        # 巡检页说一句无关闲聊：应只记日志，不改页、不播报
        r = c.perform("今天天气怎么样", expect_any=["天气", "今天"],
                      expect_branch=[("flow.branch", {"branch": "patrol_ignored"})],
                      expect_tts=False, allow_retry=2)
        scr = c.h.tail.latest_screen()
        c.check("巡检页闲聊不切页", scr.get("page") == "patrol",
                detail={"page": scr.get("page")})
        c.check("巡检页闲聊不播报", not any(
            e.get("kind") == "voice.out.start"
            and int(e.get("seq", 0)) > int(r["input"].get("seq", 0))
            for e in c.h.tail.since(c.cursor0)), detail={"screen": scr.get("status")})
        # 模式口令：巡检 → 烹饪
        c.note("phase", name="voice_mode_switch_recipe")
        r = c.perform("烹饪模式", expect_any=["烹饪", "菜谱"],
                      expect_branch=("flow.branch", {"branch": "mode_switch",
                                                     "target": "recipe"}),
                      expect_tts=True)
        scr = c.h.tail.latest_screen()
        c.check("语音烹饪模式后页面为 recipe", scr.get("page") == "recipe",
                detail={"page": scr.get("page")})
        c.check("烹饪页菜单含 tab/语音入口", isinstance(scr.get("buttons"), list)
                and any("tab" in str(b) or "voice" in str(b) or "recipe" in str(b)
                        for b in scr.get("buttons") or []),
                detail={"buttons": scr.get("buttons")})
        c.check("烹饪模式播报文本非空", bool(r["tts_start"].get("text")),
                category="zaoling_tts", detail={"tts": r["tts_start"].get("text")})
        c.classify("scene_ok", silent_ambient=True, mode_target="recipe",
                   page=scr.get("page"), tts_sec=r["tts_end"].get("duration"))


# ===========================================================================
# Q2 · 用户时序：长播报中抢话 → 归因为 TTS 静音窗/测试时序；播完后「暂停」生效
# ===========================================================================
def test_q2_user_timing_barge_during_tts_then_pause(harness):
    with Case(harness, "Q2", "播报中抢话归因 + 播完后说暂停", "用户时序") as c:
        c.ensure_patrol()
        c.wait_idle()
        # 从巡检说「烹饪模式」触发长播报，在播报开始后插话（不能等 perform 结束）
        cur2 = c.h.tail.cursor()
        u0 = c._play_say("烹饪模式", role="trigger_long_tts")
        in2 = None
        deadline = time.time() + 10
        while time.time() < deadline:
            in2 = c.h.tail.wait(
                cur2, lambda r: r.get("kind") == "voice.input"
                and _tokens_any(str(r.get("text", "")), ["烹饪", "菜谱"]), 0.5)
            if in2:
                break
        c.check("长播报触发句已被识别", in2 is not None,
                category="asr_misrecognized", detail={"after": cur2})
        tts_start = c.h.tail.wait(
            c._index_of(in2), lambda r: r.get("kind") == "voice.out.start", 8.0)
        c.check("长播报已开始", tts_start is not None, category="zaoling_tts")
        # 播报进行中插入「下一步」：作为抢话尝试记录
        ib = c._play_say("下一步", role="interrupt_attempt",
                         note="TTS 播放期间抢话：验证常驻监听 pause 门控与归因")
        tts_end = c.wait_tts_end_after(tts_start)
        # 判定抢话是否确实落在 TTS 窗口内
        overlap = (float(ib["start_ts"]) < float(tts_end.get("ts", 0))
                   and float(ib["end_ts"]) > float(tts_start.get("ts", 0)))
        c.check("抢话尝试确实与 TTS 重叠（测试有效性）", overlap,
                category="mac_speaker_test_ineffective",
                detail={"tts": [tts_start.get("ts"), tts_end.get("ts")],
                        "voice": [ib["start_ts"], ib["end_ts"]]})
        # 检查是否被采集：若没有 voice.input 匹配「下一步」，属 TTS pause 门控/用户说早了
        heard = [r for r in c.h.tail.since(c._index_of(in2) + 1)
                 if r.get("kind") == "voice.input"
                 and _tokens_any(str(r.get("text", "")), ["下一步", "步"])]
        if not heard:
            c.classify("interrupt_lost_under_tts_guard",
                       interrupt_text="下一步", tts_window_sec=round(
                           float(tts_end.get("ts", 0)) - float(tts_start.get("ts", 0)), 2),
                       conclusion="常驻监听在 TTS 播放期间被 pause（另有 0.35s 尾音），"
                                  "抢话未被采集；属已知播报互斥/用户说早了，不是 ZaoLing 分支逻辑错误")
        else:
            c.classify("interrupt_captured_during_tts",
                       heard=[r.get("text") for r in heard[:3]])
        # 播完后等 0.8s（尾音窗口 0.35s）说「暂停」：应命中 voice_stop，且不再播报
        time.sleep(0.8)
        r = c.perform("暂停", expect_any=["暂停"],
                      expect_branch=[("flow.branch", {"branch": "recipe_voice",
                                                      "outcome": "stop"}),
                                     ("ui.event", {"event": "voice_stop"})],
                      expect_tts=False, allow_retry=2)
        scr = c.h.tail.latest_screen()
        c.check("暂停后 UI 反馈已更新",
                "不播" in str(scr.get("recipe_status", "")) or "停" in str(scr.get("recipe_status", "")),
                detail={"recipe_status": scr.get("recipe_status")})
        c.classify("pause_after_tts_ok", ui=scr.get("recipe_status"))


# ===========================================================================
# Q3 · 厨房时序：做菜步骤链 进度 → 下一步 → 重复 → 下一步
# ===========================================================================
def test_q3_kitchen_timing_step_chain(harness):
    with Case(harness, "Q3", "做菜步骤链：进度→下一步→重复→下一步", "厨房时序") as c:
        scr = c.ensure_cooking(need_next_steps=2)
        start_idx = int(scr.get("cook_idx") or 0)
        start_step = str(scr.get("cook_step") or "")
        start_name = str(scr.get("cook_name") or "")
        c.check("起始为活跃做菜步骤", start_idx >= 1 and start_step,
                category="board_state",
                detail={"name": start_name, "idx": start_idx, "step": start_step})
        # 1) 进度查询
        r = c.perform("做到哪了", expect_any=["做到哪", "进度"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice",
                          "outcome": lambda v: v in ("resume_status", "cook")}),
                      expect_tts=True, tts_any=["第", "步"])
        heard_tts = str(r["tts_start"].get("text", ""))
        c.check("进度播报包含当前步", "第" in heard_tts,
                category="zaoling_tts", detail={"tts": heard_tts})
        # 2) 下一步
        r = c.perform("下一步", expect_any=["下一步"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice", "outcome": "cook"}),
                      expect_tts=True)
        scr = c.h.tail.latest_screen()
        idx2 = int(scr.get("cook_idx") or 0)
        c.check("下一步使步骤 +1", idx2 == start_idx + 1,
                detail={"before": start_idx, "after": idx2,
                        "tts": r["tts_start"].get("text")})
        step2 = str(scr.get("cook_step") or "")
        c.check("下一步后步骤文本已变化", bool(step2) and step2 != start_step,
                detail={"before": start_step, "after": step2})
        # 3) 重复当前步：步骤不前进，但重新播报当前步骤
        r = c.perform("重复", expect_any=["重复", "再说"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice", "outcome": "cook"}),
                      expect_tts=True)
        scr = c.h.tail.latest_screen()
        idx3 = int(scr.get("cook_idx") or 0)
        c.check("重复不推进步骤", idx3 == idx2,
                detail={"before": idx2, "after": idx3})
        c.check("重复有播报当前步骤", bool(r["tts_start"].get("text")),
                category="zaoling_tts", detail={"tts": r["tts_start"].get("text")})
        # 4) 再下一步：进度 +1
        r = c.perform("下一步", expect_any=["下一步"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice", "outcome": "cook"}),
                      expect_tts=True)
        scr = c.h.tail.latest_screen()
        idx4 = int(scr.get("cook_idx") or 0)
        c.check("第二次下一步使步骤再 +1", idx4 == idx3 + 1,
                detail={"before": idx3, "after": idx4,
                        "tts": r["tts_start"].get("text")})
        c.classify("step_chain_ok", start=start_idx, sequence=[idx2, idx3, idx4])


# ===========================================================================
# Q4 · 系统时序：做菜中「改食材」被拒且不破坏状态；临时提醒到点只响一次
# ===========================================================================
def test_q4_system_timing_boundary_and_alarm(harness):
    with Case(harness, "Q4", "做菜中改食材被拒 + 10秒提醒到点播报", "系统时序") as c:
        scr = c.ensure_cooking(need_next_steps=0)
        before_idx = int(scr.get("cook_idx") or 0)
        before_pool = list(scr.get("pool") or [])
        before_step = str(scr.get("cook_step") or "")
        # 做菜中要求改食材：应明确拒绝，不改池、不跳步
        r = c.perform("改一下食材", expect_any=["改一下食材", "改以下食材", "改下食材"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice", "outcome": "edit_pool"}),
                      expect_tts=True, tts_any=["正在做菜", "做菜"])
        scr = c.h.tail.latest_screen()
        c.check("做菜中拒绝改食材后不跳步",
                int(scr.get("cook_idx") or 0) == before_idx
                and str(scr.get("cook_step") or "") == before_step,
                detail={"idx": scr.get("cook_idx"), "step": scr.get("cook_step")})
        c.check("做菜中拒绝改食材后食材池不变",
                list(scr.get("pool") or []) == before_pool,
                detail={"before": before_pool, "after": scr.get("pool")})
        # 临时提醒：10 秒后叫我
        mark = c.h.tail.cursor()
        r = c.perform("十秒后叫我", expect_any=["十秒", "10秒", "秒后叫我", "10"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice", "outcome": "cook"}),
                      expect_tts=True, tts_any=["叫你", "提醒", "秒"])
        c.classify("alarm_armed", tts=r["tts_start"].get("text"))
        # 等到点：应出现且只出现一次 cook_alarm + 一次「提醒/到了」播报
        alarm_ev = c.h.tail.wait(
            mark, lambda r: r.get("kind") == "ui.event"
            and r.get("event") == "cook_alarm", 45.0)
        c.check("提醒到点产生 cook_alarm 事件", alarm_ev is not None,
                category="zaoling_logic",
                detail={"after_mark": len(c.h.tail.since(mark))})
        # 注意：tick 内先走 voice sink（voice.out.enqueue/start）再写 ui.event cook_alarm，
        # 所以播报 start 可能比 cook_alarm 早几十毫秒——按闹钟事件时间窗回看。
        alarm_start = None
        for r in c.h.tail.since(mark):
            if (r.get("kind") == "voice.out.start"
                    and float(r.get("ts", 0)) >= float(alarm_ev.get("ts", 0)) - 2.0
                    and _tokens_any(str(r.get("text", "")),
                                    ["提醒", "到了", "火候"])):
                alarm_start = r
                break
        c.check("提醒到点有语音播报", alarm_start is not None,
                category="zaoling_tts", detail={"alarm_ev": alarm_ev})
        alarm_end = c.wait_tts_end_after(alarm_start, 80.0)
        c.check("提醒播报正常结束", alarm_end.get("ok") is True,
                category="zaoling_tts", detail={"end": alarm_end})
        # 再观察 3s：同一提醒不得重复触发
        time.sleep(3.0)
        alarms = [r for r in c.h.tail.since(mark)
                  if r.get("kind") == "ui.event" and r.get("event") == "cook_alarm"]
        c.check("提醒到点只响一次（幂等）", len(alarms) == 1,
                detail={"alarms": len(alarms)})
        c.classify("alarm_fired_once", alarm_id=alarm_ev.get("alarms"),
                   tts=alarm_start.get("text"))


# ===========================================================================
# Q5 · 用户旅程：巡检 ↔ 烹饪往返，播报/菜单一致，做菜进度不丢
# ===========================================================================
def test_q5_journey_mode_roundtrip_preserves_progress(harness):
    with Case(harness, "Q5", "巡检↔烹饪往返：菜单/播报/做菜进度保持", "用户旅程") as c:
        scr = c.ensure_cooking(need_next_steps=0)
        idx0 = int(scr.get("cook_idx") or 0)
        step0 = str(scr.get("cook_step") or "")
        name0 = str(scr.get("cook_name") or "")
        # 烹饪 → 巡检：回巡检页且有播报/巡检菜单
        r = c.perform("巡检模式", expect_any=["巡检"],
                      expect_branch=("flow.branch", {"branch": "mode_switch",
                                                     "target": "patrol"}),
                      expect_tts=True, tts_any=["巡检"])
        scr = c.h.tail.latest_screen()
        c.check("切回巡检页", scr.get("page") == "patrol",
                detail={"page": scr.get("page")})
        c.check("巡检页有菜单按钮", bool(scr.get("buttons")),
                detail={"buttons": scr.get("buttons")})
        # 巡检 → 烹饪：回到做菜页，继续保持第 idx0 步
        r = c.perform("烹饪模式", expect_any=["烹饪", "菜谱"],
                      expect_branch=("flow.branch", {"branch": "mode_switch",
                                                     "target": "recipe"}),
                      expect_tts=True, tts_any=["烹饪", "第", "步", "继续"])
        scr = c.h.tail.latest_screen()
        c.check("再回烹饪页", scr.get("page") == "recipe",
                detail={"page": scr.get("page")})
        c.check("往返后做菜进度不丢",
                int(scr.get("cook_idx") or 0) == idx0
                and str(scr.get("cook_step") or "") == step0
                and str(scr.get("cook_name") or "") == name0,
                detail={"before": [name0, idx0, step0],
                        "after": [scr.get("cook_name"), scr.get("cook_idx"),
                                  scr.get("cook_step")]})
        c.check("回到烹饪的播报提到当前进度", "第" in str(r["tts_start"].get("text", "")),
                category="zaoling_tts", detail={"tts": r["tts_start"].get("text")})
        # 语音再确认进度（换一种问法：上次做到哪了 → 当前步骤摘要）
        r = c.perform("上次做到哪了", expect_any=["上次做到哪", "上次做到", "做到哪"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice",
                          "outcome": lambda v: v in ("resume_status", "cook", "resume")}),
                      expect_tts=True, tts_any=["第", "步"])
        c.classify("journey_ok", progress=[name0, idx0, step0],
                   final_tts=r["tts_start"].get("text"))


# ===========================================================================
# Q6 · 故事：做菜中暂停播报 → 继续步骤 → 改食材被拒 → 回巡检，一条用户故事贯穿
# ===========================================================================
def test_q6_story_end_to_end_pause_step_and_leave(harness):
    with Case(harness, "Q6", "故事：暂停→下一步→改食材被拒→离开到巡检", "故事") as c:
        scr = c.ensure_cooking(need_next_steps=1)
        idx0 = int(scr.get("cook_idx") or 0)
        # 步骤前进
        r = c.perform("下一步", expect_any=["下一步"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice", "outcome": "cook"}),
                      expect_tts=True)
        scr = c.h.tail.latest_screen()
        idx1 = int(scr.get("cook_idx") or 0)
        c.check("故事：下一步推进 +1", idx1 == idx0 + 1,
                detail={"before": idx0, "after": idx1})
        # 说「暂停」停掉后续播报：应命中 stop、无新 TTS、提示可见
        r = c.perform("暂停", expect_any=["暂停"],
                      expect_branch=[("flow.branch", {"branch": "recipe_voice",
                                                      "outcome": "stop"})],
                      expect_tts=False, allow_retry=2)
        scr = c.h.tail.latest_screen()
        c.check("故事：暂停分支有 UI 反馈",
                "不播" in str(scr.get("recipe_status", "")),
                detail={"recipe_status": scr.get("recipe_status")})
        # 暂停后再说「改食材」仍应被拒（做菜态不变）
        r = c.perform("改一下食材", expect_any=["改一下食材", "改以下食材", "改下食材"],
                      expect_branch=("flow.branch", {
                          "branch": "recipe_voice", "outcome": "edit_pool"}),
                      expect_tts=True, tts_any=["正在做菜", "做菜"])
        scr = c.h.tail.latest_screen()
        c.check("故事：改食材被拒且步骤保持", int(scr.get("cook_idx") or 0) == idx1,
                detail={"idx": scr.get("cook_idx"), "expect": idx1})
        # 离开到巡检
        r = c.perform("结束烹饪模式", expect_any=["结束烹饪", "烹饪模式", "结束"],
                      expect_branch=("flow.branch", {"branch": "mode_switch",
                                                     "target": "patrol"}),
                      expect_tts=True, tts_any=["巡检"])
        scr = c.h.tail.latest_screen()
        c.check("故事：结束烹饪模式回巡检", scr.get("page") == "patrol",
                detail={"page": scr.get("page")})
        c.classify("story_ok", path=["resume_cooking", "next_step", "pause",
                                     "edit_pool_refused", "leave_patrol"],
                   final_idx=idx1)
