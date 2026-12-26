"""常驻实时相机 RealtimeCamera 测试（2026-12-21）。

对应官方 local_vlm/main.py 的权威做法：启动时建一次相机实例，独立线程
反复 read()，同一相机供实时预览 + 巡检快照，pause/resume 在语音模型加载前
让出 AX 资源。用 fake maix 验证，不依赖真板、不连 :8081。
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import board  # noqa: E402


def _wait_for(pred, timeout=2.0, step=0.01):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def test_board_run_uses_single_realtime_camera_for_live_and_capture():
    """入口接线守卫：UI 用常驻 RealtimeCamera（同一相机供预览+巡检快照），
    不得回退到每帧重开相机的 LiveFrameGrabber，也不并发开第二个相机。"""
    src = (ROOT / "scripts" / "board_run.py").read_text(encoding="utf-8")
    assert "board.RealtimeCamera" in src, "入口应使用单相机常驻实时流"
    assert "LiveFrameGrabber" not in src, "不得回退到旧 capture() 抓帧器"
    assert "LivePreviewCamera" not in src, "预览不能与巡检各开一个相机"
    assert "preopen=True" in src and "warm_small_first=" in src, \
        "相机必须在主线程预开（热启动不并发开第二个相机）"
    assert "voice_input.warmup_async()" in src, \
        "板端 ASR 必须后台预热（不阻塞主线程/触摸/语音模式）"
    assert "首次约 15 秒" not in src, "启动提示不得再写死首次约 15 秒"
    assert "start_watch(" in src and "voice_queue" in src, \
        "常驻模式语音监听必须把识别文本投递给 UI 主循环"
    assert src.index("board.RealtimeCamera(") < src.index("voice_input.warmup_async()"), \
        "首帧预览必须先于 ASR 预热启动（否则屏上要空等 15s+）"
    assert src.index("_wait_first_preview(") < src.index("voice_input.warmup_async()"), \
        "首帧要在 ASR 预热之前挂到 UI 并完成一次 render"
    assert src.index("realtime_cam.stop()") < src.index("voice_input.close("), \
        "退出必须先停相机再关闭语音（恢复 AI ISP）"
    assert "board.make_capture_fn(args.out_dir, base_camera)" in src


def test_launcher_default_interval_is_half_second():
    """launcher 常驻入口默认间隔 0.5s（≈2fps），避免 4fps 软件渲染拖满弱 CPU。"""
    src = (ROOT / "board_app" / "main.py").read_text(encoding="utf-8")
    assert 'KITCHEN_LIVE_INTERVAL", "0.5"' in src, src


def test_realtime_camera_single_instance_continuous_frames_and_snapshot(tmp_path):
    """常驻相机：只 open 一次，连续 read，a/b 两槽轮换；capture 复用当前帧不二次开相机。"""
    state = {"opens": 0, "closes": 0, "reads": 0}

    class Img:
        def to_jpeg(self, q):
            return type("J", (), {"to_bytes": lambda self: b"\xff\xd8LIVE"})()

    class Cam:
        def read(self, block=True):
            state["reads"] += 1
            return Img()

        def close(self):
            state["closes"] += 1

    class Mod:
        def Camera(self, w, h, fmt):
            state["opens"] += 1
            return Cam()

    maix = (Mod(), type("F", (), {"Format": type("Fmt", (), {"FMT_RGB888": "RGB888"})})())
    lp = board.RealtimeCamera(out_dir=tmp_path, warmup_sec=0, save_interval=0.01,
                              frame_sleep=0.001, _maix=maix)
    lp.start()
    try:
        assert _wait_for(lambda: lp.status()["seq"] >= 3, timeout=2.0)
        a, b = tmp_path / "live_a.jpg", tmp_path / "live_b.jpg"
        assert a.exists() and b.exists(), "a/b 两槽轮换写盘"
        assert state["opens"] == 1, "预览期间只允许打开一次相机"
        # 巡检快照复用当前内存帧，不新开相机
        snap = tmp_path / "stove.jpg"
        got = lp.capture(snap)
        assert got == str(snap) and snap.read_bytes() == b"\xff\xd8LIVE"
        assert state["opens"] == 1, "capture 不能二次开相机"
        assert state["reads"] >= 3
    finally:
        lp.stop()
    assert state["closes"] >= 1, "stop 后相机必须 close"


def test_realtime_camera_pause_closes_camera_and_resume_reopens(tmp_path):
    """语音加载前 pause 让出 AX 资源（真正 close），resume 后自动重开。"""
    state = {"opens": 0, "closes": 0}

    class Img:
        def to_jpeg(self, q):
            return type("J", (), {"to_bytes": lambda self: b"jpg"})()

    class Cam:
        def read(self, block=True):
            return Img()

        def close(self):
            state["closes"] += 1

    class Mod:
        def Camera(self, w, h, fmt):
            state["opens"] += 1
            return Cam()

    maix = (Mod(), type("F", (), {"Format": type("Fmt", (), {"FMT_RGB888": "x"})})())
    lp = board.RealtimeCamera(out_dir=tmp_path, warmup_sec=0, save_interval=0.01,
                              frame_sleep=0.001, _maix=maix).start()
    try:
        assert _wait_for(lambda: lp.status()["seq"] >= 1, timeout=2.0)
        lp.pause()
        assert state["closes"] >= 1, "pause 必须等相机真正 close"
        lp.resume()
        assert _wait_for(lambda: state["opens"] >= 2, timeout=2.0), "resume 后应重新打开"
        assert _wait_for(lambda: lp.latest() is not None, timeout=2.0)
    finally:
        lp.stop()
