"""板端 SenseVoice 后台预热（修复启动首次语音等 15 秒）。

根因：App 冷启动在主线程同步 warmup_sync()，/start_model 加载模型约 12–15s，
期间 UI/触摸/语音模式全部阻塞。修复：warmup_async() 把模型加载放到后台线程，
主线程立即返回进入 UI 循环；语音模式（Omni）不依赖本地 ASR 可立即使用。
"""
import time

from kitchen import board


def _pcm(nbytes=4000):
    return b"\x00\x01" * (nbytes // 2)


def test_warmup_async_returns_immediately_and_becomes_ready_via_http(monkeypatch):
    v = board.BoardVoiceInput(preload=False)
    monkeypatch.setattr(v, "_prepare_ai_isp_off", lambda: None)
    monkeypatch.setattr(v, "_start_keepalive", lambda: None)
    state = {"status": "not_loaded"}
    calls = []

    def fake_status():
        return state["status"]

    def fake_reload():
        calls.append(time.time())
        time.sleep(0.15)
        state["status"] = "loaded"
        return True

    monkeypatch.setattr(v, "_sense_status", fake_status)
    monkeypatch.setattr(v, "_reload_model_http", fake_reload)

    t0 = time.time()
    assert v.warmup_async() is True
    elapsed = time.time() - t0
    assert elapsed < 0.15, f"warmup_async 阻塞主线程 {elapsed:.2f}s"
    assert v.ready is False, "后台线程启动瞬间不应假报已就绪"

    deadline = time.time() + 2.0
    while not v.ready and time.time() < deadline:
        time.sleep(0.01)
    assert v.ready is True and v._asr is None, "纯 HTTP 预热完成无需创建 maix 客户端"
    assert len(calls) == 1
    assert v._warm_ready_ms is not None and v._warm_ready_ms >= 100

    monkeypatch.setattr(v, "_transcribe_pcm", lambda pcm: "今天吃什么")
    assert v.transcribe(_pcm()) == "今天吃什么"
    assert v._pcm_endpoint is True


def test_start_watch_allowed_while_warming(monkeypatch):
    v = board.BoardVoiceInput(preload=False)
    monkeypatch.setattr(v, "_prepare_ai_isp_off", lambda: None)
    monkeypatch.setattr(v, "_sense_status", lambda: "loaded")
    monkeypatch.setattr(v, "_start_keepalive", lambda: None)
    # 只验证 watch 启动门禁，不真正读麦克风/跑识别循环
    monkeypatch.setattr(v, "_watch_record_loop", lambda: None)
    monkeypatch.setattr(v, "_watch_loop", lambda on_text, step: None)
    assert v.ready is False
    assert v.start_watch(lambda txt: None, seconds=2.0) is True
    assert v._watch_thread is not None and v._watch_rec_thread is not None
    # start_watch 自动补了异步预热，不再因为未就绪直接返回 False
    deadline = time.time() + 2.0
    while not v.ready and time.time() < deadline:
        time.sleep(0.01)
    assert v.ready is True
    v.close(stop_service=False)


def test_wait_ready_waits_for_background_and_ticks(monkeypatch):
    v = board.BoardVoiceInput(preload=False)
    monkeypatch.setattr(v, "_prepare_ai_isp_off", lambda: None)
    monkeypatch.setattr(v, "_start_keepalive", lambda: None)
    monkeypatch.setattr(v, "_sense_status", lambda: "not_loaded")

    def fake_reload():
        time.sleep(0.12)
        v._ready = True
        return True

    monkeypatch.setattr(v, "_reload_model_http", fake_reload)
    ticks = []
    t0 = time.time()
    assert v.warmup_async() is True
    assert time.time() - t0 < 0.1
    assert v._wait_ready(timeout=2.0, on_tick=ticks.append) is True
    assert v.ready is True
