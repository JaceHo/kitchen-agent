"""板端预装子带 AEC 的运行时修补（不改官方磁盘文件）。

背景（真板 2026-12-21 实测）：
官方 `device/o5_vendor/subband_aec.py` 的 `_env_xcorr()` 用
`tip = min(self._far_n, near_end)` 截取 far 历史段，再用`近端窗`做互相关。
但扬声器外放的回声要 ~0.4-0.6s 后才进入麦克风，当前时刻 put 的 far 参考
在 near 窗里还没有对应回声；实时连续播放时 near 窗只比 far 末梢多几十毫秒，
互相关永远看不到 400ms 峰，导致首轮长回答全程 `locked=false / adapted=false`
（只剩 mic_duck 降 6dB，回声仍会回灌，打断也不可靠）。

修补三处（均为最小改动，延迟估计/投票/STFT 子带抑制逻辑沿用官方）：
1. `_env_xcorr`：far 取样段整体回看 `max_delay_ms`，让 near 窗拥有完整的
   `maxlag` 未来回声数据；
2. `resync`：麦克风采集断裂补时钟时，只补到 far 时钟（不越过 far）。
   真板长回答中 GIL 卡顿会让 far/near 同时停走，官方无条件补满 gap 会把
   near 推成比 far 超前 0.9~1.6s，之后每帧 `far_read(未来)` 返回 None，
   AEC 整段直通（实测 30s 回答只处理 51 帧）。
3. STFT 帧内 G 学习：官方每帧调用 `np.nanpercentile(..., axis=1)` 在 AX630C
   上单帧约 25ms，而 hop 只有 16ms → 处理速度只有 0.6x 实时，采集线程被拖到
   欠载 300–700ms（真板 2026-12-23 定位）。改为每 4 帧用 `np.sort` 计算同一
   分位数（在线滑窗 48 帧，更新粒度 64ms，对缓慢音量变化无感），单帧耗时
   降到 ~2ms；仍保持同一条带能量抑制逻辑。
环境变量 `KITCHEN_OMNI_AEC_FIX=0` 可关闭以便回退/对比；
`KITCHEN_OMNI_AEC_FIXED_DELAY_MS` 默认 160（低延迟 aplay 实测声学延迟），
显式设为 0 可回退到动态锁定。
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import sys
from pathlib import Path

log = logging.getLogger(__name__)

_OLD_TIP_LINE = "        tip = min(self._far_n, near_end)"
_NEW_TIP_LINE = ("        tip = min(self._far_n,\n"
                 "                  max(0, near_end - self._maxlag))")
_OLD_RESYNC_BLOCK = """        n = int(gap_seconds * self.sample_rate)
        if n <= 0:
            return
        with self._lock():
            self._ring_write(self._near_ring, self._near_n,
                             np.zeros(n, np.float32))
            self._near_n += n"""
_NEW_RESYNC_BLOCK = """        with self._lock():
            # 只补到 far 时钟：far 也因 GIL 停顿时不能把 near 推成超前，
            # 否则后续 far_read(未来) 全失败，整段 AEC 直通。
            n = min(int(gap_seconds * self.sample_rate),
                    max(0, self._far_n - self._near_n))
            if n <= 0:
                return
            self._ring_write(self._near_ring, self._near_n,
                             np.zeros(n, np.float32))
            self._near_n += n"""
_OLD_PCT_BLOCK = """        if far_active and self._ghist_n >= 8:
            with np.errstate(invalid="ignore", all="ignore"):
                q = np.nanpercentile(self._ghist, self._g_q * 100.0, axis=1)
            ok = np.isfinite(q) & (q > 0)
            self._G[ok] = q[ok]
            self._g_seen |= ok"""
_NEW_PCT_BLOCK = """        if far_active and self._ghist_n >= 8 and (self._ghist_n % 4) == 0:
            # 与 np.nanpercentile(hist, q*100, axis=1) 同语义，但按行 sort 取代
            # 通用 quantile（板端实测单帧 25ms -> <0.3ms，避免采集欠载）。
            h = self._ghist
            fin = ~np.isnan(h)
            cnt = fin.sum(axis=1)
            hs = np.sort(np.where(fin, h, np.inf), axis=1)
            idx = np.clip((self._g_q * (cnt - 1)).astype(np.int32),
                          0, self._GH - 1)
            q = hs[np.arange(self._nb), idx]
            q = np.where(cnt > 0, q, np.nan)
            ok = np.isfinite(q) & (q > 0)
            self._G[ok] = q[ok]
            self._g_seen |= ok"""
_OLD_APLAY_BLOCK = """            self._proc = subprocess.Popen(
                ["aplay", "-q", "-D", "plughw:0,1", "-r", str(target),
                 "-f", "S16_LE", "-c", "1"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)"""
_NEW_APLAY_BLOCK = """            self._proc = subprocess.Popen(
                ["aplay", "-q", "-D", "plughw:0,1",
                 "-B", "120000", "-F", "30000",
                 "-r", str(target), "-f", "S16_LE", "-c", "1"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)"""
_MARKER = "_kitchen_lock_window_fixed"
_AUDIO_MARKER = "_kitchen_low_latency_fixed"


def audio_low_latency_enabled() -> bool:
    raw = str(os.environ.get("KITCHEN_OMNI_AUDIO_LOW_LATENCY", "1")).strip().lower()
    return raw not in ("0", "off", "false", "no")


def patch_audio_io_source(source: str) -> str | None:
    """给板端 aplay 子进程加低延迟 ALSA 缓冲，稳定 far/near 声学延迟。"""
    if _NEW_APLAY_BLOCK in source:
        return source
    if _OLD_APLAY_BLOCK not in source:
        return None
    return source.replace(_OLD_APLAY_BLOCK, _NEW_APLAY_BLOCK, 1)


def apply_audio_io_low_latency_fix(audio_file: Path, app_dir: Path) -> bool:
    """在导入 AudioIO 之前以低延迟 aplay 版本替换模块（幂等；不改磁盘文件）。

    真板实测（2026-12-23）：默认 ALSA 缓冲下 far push→麦克风回声约 540ms，
    且随播放队列波动；加 `-B 120000 -F 30000` 后约 160ms，错锁 118/130/400/590
    的周期峰大幅减少。
    """
    if not audio_low_latency_enabled():
        return False
    try:
        path = Path(audio_file).resolve()
        root = Path(app_dir).resolve()
        rel = path.relative_to(root)
        module_name = ".".join(rel.with_suffix("").parts)
        package_name = ".".join(rel.parts[:-1])
    except Exception:  # noqa: BLE001
        return False
    try:
        existing = sys.modules.get(module_name)
        if existing is not None and getattr(existing, _AUDIO_MARKER, False):
            return True
        source = path.read_text(encoding="utf-8")
        patched = patch_audio_io_source(source)
        if patched is None:
            log.warning("未识别的官方 audio_io 版本，跳过 aplay 低延迟修补：%s", path)
            return False
        parent = importlib.import_module(package_name)
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        if spec is None:
            return False
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = package_name
        mod.__file__ = str(path)
        exec(compile(patched, str(path), "exec"), mod.__dict__)  # noqa: S102
        setattr(mod, _AUDIO_MARKER, True)
        sys.modules[module_name] = mod
        setattr(parent, rel.parts[-1][:-3], mod)
        log.info("已应用 aplay 低延迟缓冲修补（-B 120000 -F 30000）：%s", module_name)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("aplay 低延迟修补失败（继续用官方实现）：%s: %s",
                    type(e).__name__, e)
        return False


def aec_fix_enabled() -> bool:
    raw = str(os.environ.get("KITCHEN_OMNI_AEC_FIX", "1")).strip().lower()
    return raw not in ("0", "off", "false", "no")


def patch_subband_source(source: str) -> str | None:
    """修补 far 取样窗 + resync 时钟上限 + 固定声学延迟（默认 160ms）；版本不符返回 None。"""
    if _OLD_TIP_LINE in source:
        source = source.replace(_OLD_TIP_LINE, _NEW_TIP_LINE, 1)
    elif _NEW_TIP_LINE not in source:
        return None
    if _OLD_RESYNC_BLOCK in source:
        source = source.replace(_OLD_RESYNC_BLOCK, _NEW_RESYNC_BLOCK, 1)
    if _OLD_PCT_BLOCK in source:
        source = source.replace(_OLD_PCT_BLOCK, _NEW_PCT_BLOCK, 1)
    fixed_anchor = """        self._jump = []                              # 锁定后大跳变投票缓存

        # STFT 流式状态"""
    if fixed_anchor in source and "KITCHEN_OMNI_AEC_FIXED_DELAY_MS" not in source:
        source = source.replace(fixed_anchor, """        self._jump = []                              # 锁定后大跳变投票缓存
        import os as _os
        _fixed_ms = float(_os.environ.get("KITCHEN_OMNI_AEC_FIXED_DELAY_MS", "160") or 0)
        self._fixed_delay_samples = int(round(sr * _fixed_ms / 1000.0)) if _fixed_ms > 0 else 0
        if self._fixed_delay_samples > 0:
            self._locked = True
            self._delay = self._fixed_delay_samples
            self._next_recheck = 10 ** 12
            log.info("[sub] 固定声学延迟 %.0fms（跳过动态重估）", _fixed_ms)
        # STFT 流式状态""", 1)
    lock_anchor = """    def _maybe_lock(self) -> None:
        near_end = self._near_n"""
    if lock_anchor in source and "_fixed_delay_samples" in source and \
            "if getattr(self, \"_fixed_delay_samples\", 0) > 0:" not in source:
        source = source.replace(lock_anchor, """    def _maybe_lock(self) -> None:
        if getattr(self, "_fixed_delay_samples", 0) > 0:
            # reset() 会把 _locked 清掉（start_mic 调 reset），固定延迟每帧重新钉住。
            self._locked = True
            self._delay = self._fixed_delay_samples
            return
        near_end = self._near_n""", 1)
    if _NEW_TIP_LINE not in source:
        return None
    return source


def apply_lock_window_fix(subband_file: Path, app_dir: Path) -> bool:
    """在导入 AudioIO 之前替换 module 内的 SubbandSuppressor（幂等）。"""
    if not aec_fix_enabled():
        return False
    try:
        path = Path(subband_file).resolve()
        root = Path(app_dir).resolve()
        rel = path.relative_to(root)
        module_name = ".".join(rel.with_suffix("").parts)
        package_name = ".".join(rel.parts[:-1])
    except Exception:  # noqa: BLE001
        return False
    try:
        existing = sys.modules.get(module_name)
        if existing is not None and getattr(existing, _MARKER, False):
            return True
        source = path.read_text(encoding="utf-8")
        patched = patch_subband_source(source)
        if patched is None or patched == source:
            if patched is None:
                log.warning("未识别的官方 subband_aec 版本，跳过锁定窗修补：%s", path)
            return False
        parent = importlib.import_module(package_name)
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        if spec is None:
            return False
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = package_name
        mod.__file__ = str(path)
        exec(compile(patched, str(path), "exec"), mod.__dict__)  # noqa: S102
        setattr(mod, _MARKER, True)
        sys.modules[module_name] = mod
        setattr(parent, rel.parts[-1][:-3], mod)
        log.info("已应用 subband AEC 锁定取样窗修补：%s", module_name)
        return True
    except Exception as e:  # noqa: BLE001 — 修补失败安全回退官方实现
        log.warning("subband AEC 修补失败（继续用官方实现）：%s: %s",
                    type(e).__name__, e)
        return False
