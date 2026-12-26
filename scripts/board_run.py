#!/usr/bin/env python3
"""松果CAM 板端巡检入口（qa profile）。

用法（板上）：
  set -a; . /root/.config/zaoling/map.env; set +a
  cd /maixapp/zaoling
  KITCHEN_ENV=qa python3 scripts/board_run.py --rounds 1 --mode home --targets stove,sink,person

真实现场（全量三目标）：默认 KITCHEN_TARGETS（灶台 / 水槽 / 人在场）。
每次巡检：占 busy 锁 → 每目标取帧（相机预热+抓图+close）→ MAP 判定 →
分级动作（屏幕告警 / VoxCPM2 语音 / Server酱推送）→ 事件哈希链落盘。
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import sys
import tempfile
import threading
import time
from dataclasses import fields as dc_fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import board, local_cv, omni_realtime, settings, social, vision, visual_verify  # noqa: E402
from kitchen import household_presets, state as state_mod  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.prefilter import PrefilterState  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


def load_env_file(path: str | Path) -> dict[str, str]:
    """读取 KEY=VALUE 形式的 env 文件（忽略注释/空行）；不打印值。"""
    loaded: dict[str, str] = {}
    p = Path(path).expanduser()
    if not p.exists():
        raise SystemExit(f"env 文件不存在：{p}")
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k:
            os.environ.setdefault(k, v)
            loaded[k] = v
    return loaded


READY_GREETING = social.BASE_GREETING


def _greet_ready(ui, seconds: float = 6.0, now: float | None = None) -> bool:
    """语音监听就绪后的社交化开场：按时段问候 + 两个高频口令。"""
    greeting = social.ready_greeting(now)
    try:
        ui.set_status(greeting)
        ui.set_notice(greeting, seconds=seconds)
        # 唤醒/就绪统一反馈：1 次短闪 + 单短音 + 青绿边框（板端声光电屏规范）
        _fb = getattr(ui, "emit_feedback", None)
        if callable(_fb):
            _fb("wake", source="greet", voice=greeting)
        ui.render()
        return True
    except Exception as e:  # noqa: BLE001 — 屏上问候失败不能拦住主循环
        print(f"[kitchen] 就绪问候上屏失败：{type(e).__name__}: {e}",
              file=sys.stderr)
        return False


def resolve_log() -> str:
    raw = str(settings.get("log", "") or "").strip()
    if not raw:
        return str(ROOT / "data" / "events.jsonl")
    p = Path(raw)
    return str(p if p.is_absolute() else (ROOT / p).resolve())


def parse_targets(spec: str) -> list[dict]:
    if not spec.strip():
        return list(KITCHEN_TARGETS)
    want = [x.strip() for x in spec.split(",") if x.strip()]
    by_id = {t["id"]: t for t in KITCHEN_TARGETS}
    missing = [x for x in want if x not in by_id]
    if missing:
        raise SystemExit(f"未知目标：{missing}（可选：{sorted(by_id)}）")
    return [by_id[x] for x in want]


def load_state(path: str | None, default_mode: str) -> KitchenState:
    if not path or not Path(path).exists():
        return KitchenState(mode=default_mode)
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        valid = {f.name for f in dc_fields(KitchenState)}
        st = KitchenState(**{k: v for k, v in d.items() if k in valid})
        st.mode = default_mode
        return st
    except Exception as e:  # noqa: BLE001 — 坏状态文件不能拦路
        print(f"[kitchen] 状态文件损坏，重新开始：{type(e).__name__}: {e}", file=sys.stderr)
        return KitchenState(mode=default_mode)


def save_state(path: str, st: KitchenState) -> None:
    data = {f.name: getattr(st, f.name) for f in dc_fields(KitchenState)}
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def make_sinks(args) -> dict:
    sinks = board.make_sinks(push=not args.no_push)
    if args.no_screen:
        def screen_only(msg: str) -> bool:
            print(f"<screen_alert> {msg}")
            return True
        sinks["screen_alert"] = screen_only
        sinks["manual_confirm"] = lambda msg: (print(f"<manual_confirm> {msg}"), True)[1]
    if args.no_voice:
        def voice_only(msg: str) -> bool:
            print(f"<voice_callout> {msg}")
            return True
        sinks["voice_callout"] = voice_only
    return sinks


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="松果CAM 板端 灶灵 ZaoLing 巡检入口")
    ap.add_argument("--env-file", default="", help="KEY=VALUE env 文件（如 /root/.config/zaoling/map.env）")
    ap.add_argument("--mode", choices=["home", "away"], default="home")
    ap.add_argument("--rounds", type=int, default=1, help="0 = 无限循环（板上常驻）")
    ap.add_argument("--interval", type=float, default=20.0, help="轮次间隔秒")
    ap.add_argument("--targets", default="", help="逗号分隔目标 id；默认 KITCHEN_TARGETS")
    ap.add_argument("--out-dir", default=str(Path(tempfile.gettempdir()) / "kitchen_board_frames"))
    ap.add_argument("--log", default="", help="事件链路径；默认 settings.log")
    ap.add_argument("--json-out", default="", help="把最近一轮报告写到此 JSON")
    ap.add_argument("--state-file", default="", help="跨轮状态持久化 JSON")
    ap.add_argument("--no-screen", action="store_true")
    ap.add_argument("--no-voice", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--lock", default=board.DEFAULT_BUSY_LOCK, help="busy 锁路径（空串关闭）")
    ap.add_argument("--ui", action="store_true", help="前台触屏 UI 模式（launcher 应用入口用）")
    ap.add_argument("--snapshot", default="", help="UI 模式：渲染后把当前画布存此路径（调试）")
    ap.add_argument("--resume-file", default="",
                    help="UI 模式：跨重启续做/偏好持久化 JSON；默认与 log 同目录的 resume.json")
    ap.add_argument("--photo-inbox", default="",
                    help="补拍收件箱目录；设置后启用「手机补图」")
    ap.add_argument("--live-interval", type=float, default=0.0,
                    help="烹饪页实时台面预览抓帧间隔秒（0=关闭；板端 launcher 默认 0.5≈2fps；只喂预览不触发识别）")
    ap.add_argument("--no-voice-input", action="store_true",
                    help="关闭板载「随口说」语音输入（SenseVoice）")
    ap.add_argument("--no-local-cv", action="store_true",
                    help="关闭板端本地 YOLO/Pose 人在场旁证（失败时本就会自动降级）")
    ap.add_argument("--no-prefilter", action="store_true",
                    help="关闭帧差预筛（默认开启：静止帧复用旧判定省 VLM 调用）")
    ap.add_argument("--prefilter-threshold", type=float,
                    default=float(os.environ.get("KITCHEN_PREFILTER_THRESHOLD", "6.0")),
                    help="16×16 灰度帧差阈值（0–255，默认 6.0；越大越省但更迟钝）")
    ap.add_argument("--prefilter-unknown-retry-sec", type=float,
                    default=float(os.environ.get(
                        "KITCHEN_PREFILTER_UNKNOWN_RETRY_SEC", "120")),
                    help="同画面 unknown/JSON 损坏判定的重试间隔秒（默认 120；0 关闭复用）")
    ap.add_argument("--no-omni", action="store_true",
                    help="关闭 MiniCPM-o 实时问答（进程内会话 + 官方应用交接）")
    ap.add_argument("--voice-seconds", type=float, default=4.0,
                    help="随口说录音时长秒（默认 4）")
    ap.add_argument("--idle-dim-sec", type=float,
                    default=float(os.environ.get("KITCHEN_IDLE_DIM_SEC", "30")),
                    help="无操作多少秒后屏幕降亮（默认 30；0=不降亮；家庭预设可覆盖默认，CLI/env 优先）")
    ap.add_argument("--idle-sleep-sec", type=float,
                    default=float(os.environ.get("KITCHEN_IDLE_SLEEP_SEC", "90")),
                    help="无操作多少秒后熄屏休眠（默认 90；0=关闭闲时休眠；"
                         "仅安全巡检 safe 且无告警时生效；家庭预设可覆盖默认，CLI/env 优先）")
    ap.add_argument("--idle-sleep-audio", action="store_true",
                    default=os.environ.get("KITCHEN_IDLE_SLEEP_AUDIO") == "1",
                    help="休眠时同时暂停常驻语音监听（默认保留 ASR 以便语音唤醒；"
                         "开启后只能触摸唤醒）")
    ap.add_argument("--sleep-patrol-sec", type=float,
                    default=float(os.environ.get("KITCHEN_SLEEP_PATROL_SEC", "60")),
                    help="闲时熄屏/降亮后的巡检间隔秒（默认 60；0=关闭此档降频，"
                         "不会超过 0 时仍按基准 --interval）")
    ap.add_argument("--night-patrol-sec", type=float,
                    default=float(os.environ.get("KITCHEN_NIGHT_PATROL_SEC", "120")),
                    help="夜间安静时段（--night-start ~ --night-end）且屏幕空闲时的"
                         "巡检间隔秒（默认 120；0=关闭夜间降频）")
    ap.add_argument("--dark-patrol-sec", type=float,
                    default=float(os.environ.get("KITCHEN_DARK_PATROL_SEC", "120")),
                    help="画面亮度低于阈值且屏幕空闲时的巡检间隔秒（默认 120；0=关闭）")
    ap.add_argument("--night-start", default=os.environ.get("KITCHEN_NIGHT_START", "23:00"),
                    help="夜间安静时段开始（本地 HH:MM，默认 23:00，支持跨零点）")
    ap.add_argument("--night-end", default=os.environ.get("KITCHEN_NIGHT_END", "06:00"),
                    help="夜间安静时段结束（本地 HH:MM，默认 06:00，不含结束点）")
    ap.add_argument("--dark-luma-threshold", type=float,
                    default=float(os.environ.get("KITCHEN_DARK_LUMA_THRESHOLD", "35")),
                    help="暗光判定阈值（16×16 灰度平均亮度 0–255，默认 35）")
    return ap


def main(argv=None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = _build_parser().parse_args(argv)
    # 显式 CLI 参数优先于家庭预设（用于演示/调试覆盖）
    args._cli_idle_dim = any(a == "--idle-dim-sec" or a.startswith("--idle-dim-sec=")
                             for a in raw_argv)
    args._cli_idle_sleep = any(a == "--idle-sleep-sec" or a.startswith("--idle-sleep-sec=")
                               for a in raw_argv)

    if args.env_file:
        load_env_file(args.env_file)
    os.environ.setdefault("KITCHEN_ENV", "qa")
    lease = None
    # dev 本地运行：按需自动拉起本机模型服务（VLM + 语音），退出/停止时自动释放。
    # 已在运行的服务只复用不接管；qa/prod 不会触发本机模型。
    if settings.profile() == "dev" and os.environ.get("KITCHEN_DEV_AUTOSTART") != "0":
        services = ["vlm"]
        need_voice = (not args.no_voice) or (args.ui and not args.no_voice_input)
        if need_voice:
            services.append("voice")
        try:
            from misc_service import lifecycle
            lease = lifecycle.acquire(
                services, default=tuple(services), best_effort=True,
                source="board_run")
        except Exception as e:  # noqa: BLE001 — 自动拉起失败时保持原有诚实报错路径
            print(f"[kitchen] dev 本机模型服务自动拉起跳过：{type(e).__name__}: {e}",
                  file=sys.stderr)
            lease = None
    try:
        return _run(args)
    finally:
        if lease is not None:
            lease.close()


def _wait_first_preview(ui, cam, *, timeout: float = 2.5,
                        poll: float = 0.05) -> bool:
    """等待实时相机写出首帧并立刻挂到 UI（ASR 预热前先把画面亮出来）。"""
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        try:
            frame = cam.latest() if cam is not None else None
        except Exception:  # noqa: BLE001 — 相机线程失败时交回启动流程兜底
            frame = None
        if frame:
            try:
                ui.set_live_frame(frame, now=time.time())
            except Exception:  # noqa: BLE001
                return False
            return True
        if time.time() >= deadline:
            return False
        time.sleep(max(0.01, float(poll)))


def _run(args) -> int:
    targets = parse_targets(args.targets)
    log_path = args.log or resolve_log()
    # 2026-12-25 日志自愈：硬断电后 JSONL 可能出现 NUL 空洞/坏行，启动时
    # 先备份原文件再原子修复（纯篡改 hash_mismatch 不重链），并让后续追加
    # 使用 fsync 落盘。修复失败不阻断启动。
    try:
        from kitchen import log_health
        _repair = log_health.repair_data_logs(Path(log_path).resolve().parent)
        for _it in _repair.get("files", []):
            if _it.get("repaired"):
                print(f"[kitchen] 日志自愈：{Path(_it['file']).name} 保留 {_it['lines_kept']} 行"
                      f"（剔除 {_it['lines_removed']} 坏行，NUL {_it['nul_bytes']} 字节，"
                      f"备份 {Path(_it['backup']).name}）", flush=True)
    except Exception as e:  # noqa: BLE001 — 自愈失败不能拦路
        print(f"[kitchen] 日志自愈跳过：{type(e).__name__}: {e}", flush=True)
    # 部署/系统重启会发 SIGTERM：Python 默认直接终止，不跑 finally，相机/语音的
    # AX/ISP/VO 资源不会显式释放，多次部署后会耗尽 AX_POOL（新 App 屏显初始化卡死）。
    # 用事件标志触发主循环正常退出，统一走 finally 停相机、关语音再退出。
    exit_event = threading.Event()

    def _on_exit_signal(signum, frame):  # noqa: ANN001, ARG001
        if exit_event.is_set():
            return
        exit_event.set()
        # 只设标志时，若主线程正卡在巡检 HTTP/相机调用里要等超时才退出，
        # 部署脚本等到超时会 kill -9 导致 AX_POOL 泄漏。抛 SystemExit
        # 立即中断阻塞调用并沿栈执行 finally 释放相机/语音资源。
        raise SystemExit(0)

    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _on_exit_signal)
        except (ValueError, OSError):
            pass
    # 家庭场景预设/管理台硬件参数（与 log 同目录的 household.json）：
    # - 安全宽限：作用于状态机全局阈值（本次进程，并支持运行中热更新）
    # - 音色：通过 KITCHEN_HOUSEHOLD_DIR 让 voice_profiles 每次 TTS 读取最新选择；
    #   不再把指令写进环境变量——环境变量会压过管理台后续修改，导致「保存了不生效」
    # - 休眠：仅当 CLI 与 KITCHEN_IDLE_*_SEC 都未显式指定时作为默认值并热更新
    _household_dir = Path(log_path).resolve().parent
    os.environ["KITCHEN_HOUSEHOLD_DIR"] = str(_household_dir)
    household = household_presets.runtime_settings(_household_dir)
    if household.get("preset_id"):
        _s = household["safety"]
        state_mod.apply_runtime_limits(
            stove_hot_threshold=_s["stove_hot_threshold"],
            person_grace_sec=_s["person_grace_sec"],
            away_return_grace_sec=_s["away_return_grace_sec"],
            ack_sec=_s["ack_sec"],
        )
        _hv = household.get("voice") or {}
        print(f"[kitchen] 家庭场景预设：{household.get('label')} · "
              f"离开宽限 {_s['away_return_grace_sec']:g}s · "
              f"降亮 {household['power']['idle_dim_sec']:g}s / "
              f"休眠 {household['power']['idle_sleep_sec']:g}s · "
              f"音色 巡检「{(_hv.get('patrol') or {}).get('label', '沉稳男声')}」/"
              f"菜谱「{(_hv.get('recipe') or {}).get('label', '亲切女声')}」", flush=True)
    state = load_state(args.state_file or None, args.mode)
    cam_lock = threading.Lock()
    realtime_cam = None
    base_camera = board.BoardCamera()
    analyze_fn = vision.analyze_image
    sinks = make_sinks(args)
    local_model = (os.environ.get("KITCHEN_YOLO_POSE_MODEL")
                   or settings.get("local_cv.person_model", None))
    local_probe_fn = local_cv.make_person_probe(
        enabled=not args.no_local_cv and os.environ.get("KITCHEN_NO_LOCAL_CV") != "1",
        model_path=local_model,
        profile_name=settings.profile())
    prefilter = PrefilterState(
        threshold=args.prefilter_threshold,
        enabled=(not args.no_prefilter
                 and os.environ.get("KITCHEN_NO_PREFILTER") != "1"),
        unknown_retry_sec=args.prefilter_unknown_retry_sec)

    if args.ui:
        from kitchen import board_ui
        t_ui = time.time()
        ui = board_ui.KitchenUI()
        _, _, _, app_mod = ui._modules()
        app_need_exit = app_mod.need_exit if hasattr(app_mod, "need_exit") else (lambda: False)
        need_exit = lambda: exit_event.is_set() or bool(app_need_exit())  # noqa: E731
        state = load_state(args.state_file or None, args.mode)
        voice_input = None
        voice_queue: queue.Queue = queue.Queue()
        preview_ready = False
        run_result = None
        try:
            if args.live_interval > 0:
                # 首帧预览前置：ASR 首次 warmup ~15s，若先等 ASR 再开相机，屏上要空 18s。
                # 真机实测先开相机可在 ~1.3s 出图，且相机常驻线程与主线程 ASR warmup 可共存
                # （warmup 期间持续出帧，ASR 完成后循环立即续播，无需 320×240 小口）。
                try:
                    warm_sec = float(settings.get("camera.warmup_sec", 0.5))
                except (TypeError, ValueError):
                    warm_sec = 0.5
                try:
                    ui.set_status("画面准备中…")
                    ui.render()
                except Exception as e:  # noqa: BLE001
                    print(f"[kitchen] 启动画面渲染失败：{type(e).__name__}: {e}",
                          file=sys.stderr)
                realtime_cam = board.RealtimeCamera(
                    out_dir=args.out_dir,
                    save_interval=max(0.05, args.live_interval),
                    warmup_sec=warm_sec,
                    preopen=True,
                    warm_small_first=False,
                ).start()
                base_camera = realtime_cam
                preview_ready = _wait_first_preview(
                    ui, realtime_cam, timeout=max(2.0, warm_sec + 1.5))
                print(f"[kitchen] 首帧预览{'已就绪' if preview_ready else '未就绪'}"
                      f"（{int((time.time() - t_ui) * 1000)}ms）", flush=True)
            if not args.no_voice_input and not exit_event.is_set():
                # dev = Mac 本机 SenseVoice（~/code/ai/sensevoice）；qa/prod = 板载 SenseVoice。
                local_dev = (settings.profile() == "dev"
                             and str(settings.get("voice.asr", "") or "") == "local_sensevoice")
                if local_dev:
                    from kitchen import local_voice
                    voice_input = local_voice.LocalVoiceInput(
                        seconds=args.voice_seconds, preload=False)
                    tip = "语音准备中…（Mac 本地 SenseVoice）"
                else:
                    # 板端：SenseVoice 模型加载（约 12–15s）放到后台线程，
                    # 主线程只把 npu/ai_isp 置 0 并入队后立即返回——UI/触摸/语音模式
                    # （Omni 走 MiniCPM-o 音频通道）都不再等本地 ASR 冷加载。
                    voice_input = board.BoardVoiceInput(
                        seconds=args.voice_seconds, preload=False)
                    tip = "画面已就绪 · 语音后台加载中（可直接点「语音」）" if preview_ready \
                        else "语音后台加载中（可直接点「语音」）"
                try:
                    ui.set_status(tip)
                    ui.render()
                except Exception as e:  # noqa: BLE001
                    print(f"[kitchen] 启动画面渲染失败：{type(e).__name__}: {e}",
                          file=sys.stderr)
                if exit_event.is_set():
                    pass
                elif local_dev:
                    if voice_input.warmup_sync():
                        print("[kitchen] 常驻语音模型已就绪", flush=True)
                        _greet_ready(ui)
                    else:
                        print(f"[kitchen] 语音模型加载失败：{voice_input.error}", file=sys.stderr)
                elif voice_input.warmup_async():
                    print("[kitchen] 语音模型后台预热中（不阻塞 UI/触摸/语音模式）", flush=True)
                else:
                    print(f"[kitchen] 语音模型后台预热启动失败：{voice_input.error}",
                          file=sys.stderr)
                if local_dev and not args.no_voice:
                    # 后台预加载 VoxCPM2（约 20s+），避免第一条告警播报卡住
                    local_voice.preload_tts_async()
            elif preview_ready and not exit_event.is_set():
                try:
                    ui.set_status("画面已就绪 · 语音监听已关闭")
                    ui.render()
                except Exception:  # noqa: BLE001
                    pass
            _base_capture = board.make_capture_fn(args.out_dir, base_camera)

            def capture_fn(target):
                with cam_lock:
                    return _base_capture(target)

            # MiniCPM-o 实时问答：进程内会话优先；预检/连接前失败时交接到官方应用（P0）
            omni_start_fn = None
            omni_stop_fn = None
            omni_available = False
            if not args.no_omni and os.environ.get("KITCHEN_NO_OMNI") != "1":
                omni_cfg = omni_realtime.OmniConfig.from_settings()
                is_local_omni = (settings.profile() == "dev"
                                 and getattr(omni_cfg, "protocol", "map") == "local")
                if is_local_omni:
                    # Mac dev：没有板端相机/AudioIO，用夹具帧 + 本机音频 worker 接通
                    # misc_service/dev.sh omni（:19080 /backend）；服务在会话启动时按需拉起。
                    from kitchen import local_omni as dev_omni
                    frame_fn = dev_omni.make_dev_frame_fn(
                        realtime_cam.latest_jpeg if realtime_cam is not None else None)
                    audio_factory = dev_omni.make_local_audio_factory()
                else:
                    frame_fn = realtime_cam.latest_jpeg if realtime_cam is not None else None
                    audio_factory = (omni_realtime.try_load_board_audio_factory(omni_cfg)
                                     if omni_cfg.enabled and frame_fn is not None else None)
                pause_watch = getattr(voice_input, "pause_watch", None) if voice_input is not None else None
                resume_watch = getattr(voice_input, "resume_watch", None) if voice_input is not None else None
                if (pause_watch is None and voice_input is not None
                        and hasattr(voice_input, "_watch_pause")):
                    pause_watch = voice_input._watch_pause.set
                    resume_watch = voice_input._watch_pause.clear
                omni_ctrl = omni_realtime.OmniMode(
                    omni_cfg,
                    frame_fn=frame_fn,
                    audio_factory=audio_factory,
                    before_audio=pause_watch,
                    after_audio=resume_watch,
                )
                omni_available = omni_ctrl.available()
                if omni_available:
                    omni_start_fn = omni_ctrl.start
                    omni_stop_fn = omni_ctrl.stop
                else:
                    print(f"[kitchen] 实时问答未启用：{omni_ctrl.inline_unavailable_reason() or '不可用'}",
                          flush=True)

            # 统一食材池注入：手机补图（收件箱）+ 随口说（板载 ASR）+ 实时台面抓帧
            upload_kwargs: dict = {}
            if args.photo_inbox:
                from kitchen import photo_inbox as pi
                box = pi.PhotoInbox(args.photo_inbox)
                push_sink = sinks.get("push")

                def _request(reason, dishes):
                    rec = box.request(reason, dishes=dishes)
                    if push_sink:
                        try:
                            push_sink(f"灶灵：{reason}。请用手机拍冰箱/橱柜上传补拍图。")
                        except Exception as e:  # noqa: BLE001 — 推送失败不能让请求变失败
                            print(f"[kitchen] 补图推送失败：{type(e).__name__}: {e}",
                                  file=sys.stderr)
                    return rec

                upload_kwargs.update({
                    "request_upload_fn": _request,
                    "collect_upload_fn": lambda ing: pi.merge_uploads(box, ing),
                })
            if voice_input is not None:
                upload_kwargs["listen_fn"] = voice_input.listen
                # 语音模式（Omni）期间常驻监听暂停；把 Omni 麦克风整句交给本地 ASR，
                # 识别结果上屏到右侧「你问」（失败自动静默，不影响实时问答）。
                if hasattr(voice_input, "transcribe"):
                    upload_kwargs["omni_user_asr_fn"] = voice_input.transcribe
                if not exit_event.is_set():
                    # 板端后台预热中也可先启动监听：_watch_loop 在模型就绪前只等不跑 ASR，
                    # 就绪后自动开始识别；本地/dev 预热已完成，行为不变。
                    # QA 追踪：给 ambient ASR 入队文本带上识别时间，便于与 Mac 扬声器
                    # 语音起止日志做实时对账；未开启 QA 追踪时保持旧的纯文本入队。
                    try:
                        from kitchen import qa_trace as _qa_trace_mod
                        _trace_ambient = _qa_trace_mod.enabled()
                    except Exception:  # noqa: BLE001
                        _trace_ambient = False

                    def _on_watch_text(txt, _q=voice_queue):
                        if _trace_ambient:
                            _now = time.time()
                            _q.put({"text": txt, "asr_ts": _now, "queued_ts": _now,
                                    "source": "ambient"})
                        else:
                            _q.put(txt)

                    started = voice_input.start_watch(_on_watch_text, seconds=3.5)
                    print(f"[kitchen] 常驻模式语音监听 {'已启动' if started else '未启动'}",
                          flush=True)
                upload_kwargs["voice_queue"] = voice_queue
                upload_kwargs["watch_pause_fn"] = voice_input.pause_watch
                upload_kwargs["watch_resume_fn"] = voice_input.resume_watch
            if realtime_cam is not None:
                upload_kwargs.update({
                    "live_interval": args.live_interval,
                    "live_frame_fn": realtime_cam.latest,
                    "eco_preview_fn": realtime_cam.set_power_eco,
                })
            # 按需视觉验证：只在步骤切换/用户说完成/风险状态变化时后台单飞调用本地 VLM，
            # 不阻塞 640×480 UI；可用 KITCHEN_VISUAL_VERIFY=0 关闭（默认开）。
            if str(os.environ.get("KITCHEN_VISUAL_VERIFY", "1")).strip() != "0":
                upload_kwargs.update({
                    "visual_verify_fn": visual_verify.verify_step,
                    "visual_risk_verify_fn": visual_verify.verify_risk,
                })
            # 闲时省电：屏幕/预览/可选语音分层休眠；0 关闭休眠时也关闭降亮。
            # 优先级：显式 CLI > 环境变量 KITCHEN_IDLE_*_SEC > 家庭预设 > 默认 30/90s。
            _idle_dim_arg = args.idle_dim_sec
            _idle_sleep_arg = args.idle_sleep_sec
            _hp = household.get("power") if isinstance(household.get("power"), dict) else {}
            if _hp:
                if not getattr(args, "_cli_idle_sleep", False) and "KITCHEN_IDLE_SLEEP_SEC" not in os.environ:
                    _idle_sleep_arg = _hp.get("idle_sleep_sec", _idle_sleep_arg)
                if not getattr(args, "_cli_idle_dim", False) and "KITCHEN_IDLE_DIM_SEC" not in os.environ:
                    _idle_dim_arg = _hp.get("idle_dim_sec", _idle_dim_arg)
            idle_sleep = max(0.0, float(_idle_sleep_arg or 0.0))
            idle_dim = max(0.0, float(_idle_dim_arg or 0.0)) if idle_sleep > 0 else 0.0
            _power_env_override = ("KITCHEN_IDLE_SLEEP_SEC" in os.environ
                                   or "KITCHEN_IDLE_DIM_SEC" in os.environ)
            _household_power_live = not (
                getattr(args, "_cli_idle_sleep", False)
                or getattr(args, "_cli_idle_dim", False)
                or _power_env_override)
            upload_kwargs.update({
                "idle_dim_sec": idle_dim,
                "idle_sleep_sec": idle_sleep,
                "idle_sleep_audio": bool(args.idle_sleep_audio),
                "household_power": _household_power_live,
            })
            sleep_patrol = max(0.0, float(args.sleep_patrol_sec or 0.0))
            night_patrol = max(0.0, float(args.night_patrol_sec or 0.0))
            dark_patrol = max(0.0, float(args.dark_patrol_sec or 0.0))
            dark_threshold = float(args.dark_luma_threshold)
            upload_kwargs.update({
                "sleep_patrol_sec": sleep_patrol,
                "night_patrol_sec": night_patrol,
                "dark_patrol_sec": dark_patrol,
                "night_start": str(args.night_start),
                "night_end": str(args.night_end),
                "dark_luma_threshold": dark_threshold,
            })
            if idle_sleep > 0:
                print(f"[kitchen] 闲时省电已启用：降亮 {idle_dim:g}s / 熄屏 {idle_sleep:g}s"
                      f"（语音唤醒{'关闭，仅触摸' if args.idle_sleep_audio else '保持'}）",
                      flush=True)
            if args.interval > 0 and (sleep_patrol > 0 or night_patrol > 0 or dark_patrol > 0):
                print(f"[kitchen] 智能巡检降频：基准 {args.interval:g}s · 闲时 {sleep_patrol:g}s"
                      f" · 夜间 {args.night_start}–{args.night_end} {night_patrol:g}s"
                      f" · 暗光(≤{dark_threshold:g}) {dark_patrol:g}s；触摸/语音/画面变化即时恢复",
                      flush=True)
            with board.busy_lock(args.lock or None):
                run_result = board_ui.run_ui_loop(
                    ui, capture_fn, analyze_fn, targets=targets, log_path=log_path,
                    state=state, mode=args.mode, interval=args.interval,
                    rounds=args.rounds,
                    sinks=board_ui.build_sinks(ui, push=not args.no_push,
                                               voice=not args.no_voice),
                    on_state=(lambda st: save_state(args.state_file, st)) if args.state_file else None,
                    need_exit=need_exit,
                    snapshot_path=args.snapshot or None,
                    resume_path=args.resume_file or None,
                    local_probe_fn=local_probe_fn,
                    prefilter=prefilter,
                    omni_available=omni_available,
                    omni_start_fn=omni_start_fn,
                    omni_stop_fn=omni_stop_fn,
                    omni_auto_return_sec=float(
                        os.environ.get("KITCHEN_OMNI_AUTO_RETURN_SEC", "25") or 0),
                    voice_mode_button=True,
                    first_use_guide=True,
                    **upload_kwargs,
                )
        finally:
            if exit_event.is_set():
                print("[kitchen] 收到退出信号，释放相机/语音资源…", flush=True)
            # 先停相机（释放 VI/VO/ISP 资源），再关语音（恢复 npu/ai_isp 并停常驻线程）：
            # 避免相机仍打开时恢复 AI ISP 导致退出卡死/资源告警（启动时相机先开、ASR 后加载已验证可共存）。
            if realtime_cam is not None:
                realtime_cam.stop()
            if voice_input is not None:
                _handoff_planned = ((run_result or {}).get("handoff_app")
                                    if isinstance(run_result, dict) else None)
                # 正常退出（回 launcher/看门狗重启）保留 sensevoice.service 进程只卸载模型，
                # 下次启动无需 systemctl 冷启动；要交接到官方应用时彻底停服务释放内存。
                voice_input.close(stop_service=bool(_handoff_planned))
        # P0：主循环已退出并在 finally 释放相机/麦克风/屏幕渲染，再切官方应用
        handoff = (run_result or {}).get("handoff_app") if isinstance(run_result, dict) else None
        if handoff:
            ok = omni_realtime.switch_app(str(handoff))
            print(f"[kitchen] 交接到 {handoff}：{'已切换' if ok else '切换失败（可手动从 launcher 打开）'}",
                  flush=True)
        return 0

    _base_capture = board.make_capture_fn(args.out_dir, base_camera)

    def capture_fn(target):
        with cam_lock:
            return _base_capture(target)


    with board.busy_lock(args.lock or None):
        done = 0
        alert_gate = {"repeat_sec": 600.0}
        event_gate: dict = {}
        while (args.rounds == 0 or done < args.rounds) and not exit_event.is_set():
            done += 1
            report = patrol(capture_fn, analyze_fn, sinks, log_path=log_path,
                            targets=targets, state=state, mode=args.mode,
                            local_probe_fn=local_probe_fn, prefilter=prefilter,
                            alert_gate=alert_gate, event_gate=event_gate)
            nxt = report.pop("next_state", None)
            if nxt is not None:
                state = nxt
                if args.state_file:
                    save_state(args.state_file, state)
            out = json.dumps(report, ensure_ascii=False)
            print(out, flush=True)
            if args.json_out:
                Path(args.json_out).write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            if args.rounds == 0 or done < args.rounds:
                deadline = time.monotonic() + max(0.0, args.interval)
                while not exit_event.is_set() and time.monotonic() < deadline:
                    time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())