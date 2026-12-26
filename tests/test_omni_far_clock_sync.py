"""0cd0a4c 回归：AEC far 时钟落后 near 时补零追平，避免 far_read 越界直通。"""
import asyncio
import threading

from kitchen.omni_realtime import RealtimeEngine


class _FakeAec:
    def __init__(self, near_n=16000):
        self.sample_rate = 16000
        self._near_n = near_n
        self._far_n = 0
        self._delay = 160
        self.pushed = 0

    def push_far(self, pcm: bytes):
        n = len(pcm) // 2
        self.pushed += n
        self._far_n += n


class _FakeAudio:
    def __init__(self, aec):
        self._aec = aec


def test_far_clock_sync_pushes_silence_until_clocks_match():
    engine = RealtimeEngine.__new__(RealtimeEngine)
    engine._stop = threading.Event()
    aec = _FakeAec(near_n=16000)
    audio = _FakeAudio(aec)

    async def run():
        task = asyncio.create_task(engine._far_clock_sync(audio))
        await asyncio.sleep(0.10)
        engine._stop.set()
        await asyncio.wait_for(task, 1.0)

    asyncio.run(run())
    assert aec.pushed >= 16000
    # 追平后误差在 40ms 余量 + 一个睡眠周期内，不会无限补零
    assert 0 <= aec._near_n - aec._far_n <= 16000 * 0.12


def test_far_clock_sync_ignores_audio_without_aec():
    engine = RealtimeEngine.__new__(RealtimeEngine)
    engine._stop = threading.Event()
    audio = type("A", (), {})()

    async def run():
        task = asyncio.create_task(engine._far_clock_sync(audio))
        await asyncio.sleep(0.06)
        engine._stop.set()
        await asyncio.wait_for(task, 1.0)

    asyncio.run(run())
