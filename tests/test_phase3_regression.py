# -*- coding: utf-8 -*-
"""Portable regression tests for Phase 3 backend, overlay, Win32 rollback, and desktop helpers.

Fully isolated: uses ASGITransport (no real TCP ports), stubbed overlay polling threads,
temporary directories, mocked Win32/registry APIs, and offscreen Qt.
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
import api as api_mod
import core.gpu as gpu_mod
from core.jobs import JobManager, MAX_QUEUED_JOBS
from core.languages import language_options
from core.live import LivePipeline
from core.providers import ProviderProfile
from core.translator import EndpointMismatchError, Translator
import ui.desktop_app as desktop_app


def _make_profile(kind: str, pid: str, base_url: str, model: str) -> ProviderProfile:
    return ProviderProfile(
        id=pid,
        name=pid,
        kind=kind,
        base_url=base_url,
        model=model,
        prompt_style="sakura",
        timeout_sec=5.0,
        live_timeout_sec=2.5,
        num_ctx=2048,
        fallback_to_local=True,
        builtin=False,
    )


def _make_isolated_live(prof: ProviderProfile) -> tuple[LivePipeline, SimpleNamespace]:
    state = SimpleNamespace(acquired=0, released=0, capture_starts=0)

    class _FakeTr:
        degraded_cpu = False
        degraded_reason = None

        def acquire_session(self, mode):
            state.acquired += 1
            return state.acquired

        def release_session(self, tok):
            state.released += 1

        async def release_live_session(self, tok):
            state.released += 1

        def get_profile_for_mode(self, mode):
            return prof

    class _FakeCapture:
        def __init__(self, on_frame, on_error=None, on_fatal_error=None):
            self._on_frame = on_frame
            self._on_error = on_error
            self._on_fatal_error = on_fatal_error
            self.device_name = "fake-loopback"
            self.pump_alive = False
            self.level = 0.0
            self.overflow_count = 0
            self.high_water_warning = False

        def start(self):
            state.capture_starts += 1
            return {"name": "fake-loopback"}

        def stop(self):
            return True

    pipe = LivePipeline.__new__(LivePipeline)
    pipe.translator = _FakeTr()
    pipe._stop_gen = 0
    pipe._control_lock = asyncio.Lock()
    pipe._running = False
    pipe._starting = False
    pipe._stale_capture = None
    pipe._session_token = None
    pipe._live_asr_engine = "sensevoice"
    pipe._device_name = "mock"
    pipe._language = "ja"
    pipe._default_language = "ja"
    pipe._target_language = "zh-TW"
    pipe._detected_source_lang = None
    pipe._session_profile = None
    pipe._run_id = 0
    pipe._seg_event = None
    pipe._translate_event = None
    pipe._loop = None
    pipe._queue = SimpleNamespace(stats=lambda: {"queue_size": 0, "queue_maxsize": 10, "dropped_segments": 0, "backlog_warning": False}, clear=lambda **kw: None)
    pipe._translate_queue = []
    pipe._last_asr_ms = 0.0
    pipe._last_translate_ms = 0.0
    pipe._last_translate_fallback = False
    pipe._last_provider_id = None
    pipe._last_used_fallback_provider = False
    pipe._caption_id = 0
    pipe._error = None
    pipe._vad_wait_samples = []
    pipe._asr_samples = []
    pipe._ttft_samples = []
    pipe._total_samples = []
    pipe._forced_split_count = 0
    pipe._translate_dropped = 0
    pipe._subscribers = []
    pipe._reset_telemetry = lambda: None
    pipe._reset_nemotron_stream_state = lambda: None
    pipe._vad = SimpleNamespace(reset=lambda: None)
    pipe._capture = None
    pipe._history = []
    pipe._fake_capture_cls = _FakeCapture
    pipe._asr_task = None
    pipe._translate_task = None
    pipe._fatal_task = None
    pipe.cfg = {"audio": {}}
    pipe.asr = SimpleNamespace(ensure_loaded=lambda **kw: None)
    pipe._ensure_live_asr_ready = lambda: None
    pipe._asr_executor = None
    pipe._audio_executor = None
    pipe._warmup_live_asr = lambda: None
    pipe._asr_worker = lambda run_id: asyncio.sleep(0)
    pipe._translate_worker = lambda run_id: asyncio.sleep(0)
    pipe._make_frame_handler = lambda run_id: (lambda *_a: None)
    pipe._make_error_handler = lambda run_id: (lambda *_a: None)
    pipe._make_fatal_error_handler = lambda run_id: (lambda *_a: None)
    pipe.nemotron_available = lambda: False
    pipe.translator.warmup_live = lambda: asyncio.sleep(0)

    async def _fake_stop_locked(preserve_error=None):
        pipe._running = False
        pipe._starting = False
        return pipe.get_status()

    pipe._stop_locked = _fake_stop_locked
    return pipe, state


async def test_s1_and_p3_2_live_start_guards() -> None:
    import core.live as live_mod

    remote_prof = _make_profile("openai_compat", "remote_14b", "https://example.invalid/v1", "sakura-14b")
    local_prof = _make_profile("ollama", "local_15b", "http://127.0.0.1:11434", "sakura-1.5b")

    # 1. Remote profile rejects missing expected_endpoint_sig and releases session
    pipe_remote, st_remote = _make_isolated_live(remote_prof)
    try:
        await pipe_remote.start(expected_endpoint_sig=None)
        raise AssertionError("Expected EndpointMismatchError for remote with missing sig")
    except EndpointMismatchError:
        assert st_remote.acquired == 1 and st_remote.released == 1 and st_remote.capture_starts == 0

    # 2. Local profile with missing sig starts cleanly and increments real FakeCapture counter (positive control)
    pipe_local, st_local = _make_isolated_live(local_prof)
    with patch.object(live_mod, "LoopbackCapture", pipe_local._fake_capture_cls):
        res_ok = await pipe_local.start(expected_endpoint_sig=None, expected_stop_gen=0)
    assert res_ok.get("running") is True
    assert st_local.acquired == 1 and st_local.capture_starts == 1, st_local

    # 3. S1 out-of-order: stop arrives FIRST, delayed start arrives with stale expected_stop_gen
    pipe_ooo, st_ooo = _make_isolated_live(remote_prof)
    old_gen = pipe_ooo.get_status()["stop_generation"]
    assert old_gen == 0
    await pipe_ooo.stop()
    assert pipe_ooo.get_status()["stop_generation"] == 1
    with patch.object(live_mod, "LoopbackCapture", pipe_ooo._fake_capture_cls):
        res = await pipe_ooo.start(
            expected_endpoint_sig=remote_prof.endpoint_signature(),
            expected_stop_gen=old_gen,
        )
    assert res.get("cancelled") is True
    assert res.get("running") is False
    assert st_ooo.capture_starts == 0
    assert st_ooo.acquired == 0, "stale start must never acquire translator session"

    # 4. API streaming size cap (>4KB -> 413), instance mismatch -> 409, invalid stop_gen -> 400
    app = api_mod.create_app()
    app.state.instance_id = "inst-current"
    app.state.shutting_down = False
    app.state.live = pipe_ooo
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        big = b'{"expected_endpoint_sig":"' + b"a" * 5000 + b'"}'
        r_big = await client.post("/v1/live/start", content=big, headers={"Content-Type": "application/json"})
        assert r_big.status_code == 413, r_big.status_code

        r_inst = await client.post("/v1/live/start", json={"expected_instance_id": "inst-old"})
        assert r_inst.status_code == 409, r_inst.status_code

        r_bad_gen = await client.post("/v1/live/start", json={"expected_stop_gen": -1})
        assert r_bad_gen.status_code == 400, r_bad_gen.status_code

        r_bool_gen = await client.post("/v1/live/start", json={"expected_stop_gen": True})
        assert r_bool_gen.status_code == 400, r_bool_gen.status_code

        r_stop = await client.post("/v1/live/stop")
        assert r_stop.status_code == 200 and r_stop.json()["instance_id"] == "inst-current"
        r_status = await client.get("/v1/live/status")
        assert r_status.json()["instance_id"] == "inst-current"
        assert r_status.json()["stop_generation"] == r_stop.json()["stop_generation"]
        with patch.object(pipe_ooo, "set_asr_engine", return_value=pipe_ooo.get_status()):
            r_engine = await client.post("/v1/live/engine", json={"engine": "nemotron"})
            assert r_engine.status_code == 200 and r_engine.json()["instance_id"] == "inst-current"

        # T2: mixed click_through + persisted style rejected BEFORE writing config.json
        with patch.object(api_mod, "update_config") as mock_upd:
            r_mixed = await client.put("/v1/overlay/prefs", json={"style": "cinema", "click_through": True})
            assert r_mixed.status_code == 400, r_mixed.status_code
            assert mock_upd.call_count == 0, "update_config must NOT run for rejected mixed PUT"

        # T3: Qt slot exception propagates as HTTP 500 instead of stale HTTP 200
        def _boom(_prefs):
            raise RuntimeError("fake GUI error")

        app.state.overlay_callbacks = {"apply_prefs": _boom}
        r_err = await client.put("/v1/overlay/prefs", json={"click_through": True})
        assert r_err.status_code == 500, r_err.status_code

    print("PASS [S1+T2+T3+P3-2-BE] real FakeCapture (1 vs 0), remote sig guard, ASGITransport 413/409/400/500")


async def test_nemotron_chinese_streamrevise_start() -> None:
    assert "zh" in language_options()["live"]["nemotron"]
    prof = _make_profile("ollama", "local_streamrevise", "http://127.0.0.1:11434", "hy-mt3")
    prof.prompt_style = "streamrevise"
    pipe, state = _make_isolated_live(prof)
    pipe._live_asr_engine = "nemotron"
    pipe.nemotron_available = lambda: True
    pipe.translator.resolve_profile = lambda mode, source, target: prof
    pipe.translator.warmup_live = lambda **kwargs: asyncio.sleep(0)
    with patch("core.live.LoopbackCapture", pipe._fake_capture_cls):
        status = await pipe.start(source_lang="zh", target_lang="en")
    assert status["running"] and state.capture_starts == 1
    assert (status["source_lang"], status["target_lang"]) == ("zh", "en")
    print("PASS Nemotron manual Chinese source with StreamRevise")


async def test_p3_4_capacity_reservation_and_flush_cancel() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out_root = Path(tmp) / "out"

        class _FakeTr:
            def __init__(self):
                self._tok = None

            def acquire_session(self, mode):
                if self._tok is not None:
                    raise RuntimeError("already held")
                self._tok = 1
                return 1

            def release_session(self, tok):
                self._tok = None

            def get_profile_for_mode(self, mode):
                return _make_profile("ollama", "local_galtransl", "http://127.0.0.1:11434", "galtransl")

        jm = JobManager(cfg={"asr": {}}, asr=SimpleNamespace(), translator=_FakeTr(), output_root=out_root)
        jm._active_job_id = "active0"
        jm._session_token = 1
        gate = asyncio.Event()

        async def _slow_stream():
            yield b"1\n00:00:01,000 --> 00:00:02,000\nhello\n\n"
            await gate.wait()

        jm._run_worker = lambda job, p: asyncio.sleep(0)  # type: ignore[method-assign]
        tasks = [
            asyncio.create_task(
                jm.create_and_start_from_stream(
                    filename=f"f{i}.srt",
                    mode="quality",
                    asr_mode="quality",
                    use_glossary=False,
                    encoding="utf-8",
                    stream_iter=_slow_stream(),
                    content_length=32,
                )
            )
            for i in range(MAX_QUEUED_JOBS + 2)
        ]
        await asyncio.sleep(0.15)
        staged_dirs = [p for p in out_root.iterdir() if p.is_dir()]
        assert len(staged_dirs) == MAX_QUEUED_JOBS
        gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        errs = [r for r in results if isinstance(r, Exception)]
        oks = [r for r in results if not isinstance(r, Exception)]
        assert len(oks) == MAX_QUEUED_JOBS and len(errs) == 2

        jm2 = JobManager(cfg={"asr": {}}, asr=SimpleNamespace(), translator=_FakeTr(), output_root=Path(tmp) / "out2")
        jm2._run_worker = lambda job, p: asyncio.sleep(0)  # type: ignore[method-assign]
        jm2._active_job_id = "busy"
        orig_to_thread = asyncio.to_thread

        async def _cancelling_to_thread(fn, *args, **kwargs):
            if getattr(fn, "__name__", "") == "flush":
                for j in jm2._jobs.values():
                    if j.status == "uploading":
                        jm2.cancel_job(j.id)
            return await orig_to_thread(fn, *args, **kwargs)

        async def _one_chunk():
            yield b"1\n00:00:01,000 --> 00:00:02,000\nhi\n\n"

        with patch("core.jobs.asyncio.to_thread", side_effect=_cancelling_to_thread):
            try:
                await jm2.create_and_start_from_stream(
                    filename="flush_cancel.srt",
                    mode="quality",
                    asr_mode="quality",
                    use_glossary=False,
                    encoding="utf-8",
                    stream_iter=_one_chunk(),
                    content_length=32,
                )
                raise AssertionError("Expected CancelledError during flush")
            except asyncio.CancelledError:
                pass
        assert all(j.status == "cancelled" for j in jm2._jobs.values())
        assert len(jm2._queue) == 0
    print("PASS [P3-4] atomic capacity reservation + flush cancel -> cancelled")


def test_r3_4_and_s3_win32_rollback_cases() -> None:
    if sys.platform != "win32":
        return
    import ui.overlay as overlay_mod

    # Case 1: R3-4 SetWindowLongPtrW succeeds, SetWindowPos fails, rollback succeeds + readback confirms 0x80008
    state = {"style": 0x80008, "swp_calls": 0}
    fake_user32 = SimpleNamespace(
        GetWindowLongPtrW=lambda _h, _i: state["style"],
        SetWindowLongPtrW=lambda _h, _i, v: (state["style"], state.__setitem__("style", int(v)))[0],
        GetWindowLongW=lambda _h, _i: state["style"],
        SetWindowLongW=lambda _h, _i, v: (state["style"], state.__setitem__("style", int(v)))[0],
        SetWindowPos=lambda *_a: (state.__setitem__("swp_calls", state["swp_calls"] + 1), 0 if state["swp_calls"] == 1 else 1)[1],
    )
    with patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}), patch.object(
        ctypes, "WinDLL", return_value=fake_user32
    ):
        assert overlay_mod._apply_win32_click_through(12345, True) is False
        assert state["style"] == 0x80008
        assert overlay_mod._LAST_WIN32_CLICK_THROUGH_ACTUAL is False

    # Case 2: S3 originally locked (0x80028), unlock SetWindowPos fails, rollback succeeds, FINAL readback fails -> UNKNOWN (None)
    state2 = {"style": 0x80028, "reads": 0, "swp": 0}

    def _get_long_s3(_h, _i):
        state2["reads"] += 1
        if state2["reads"] == 3:
            ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED on final rollback readback
            return 0
        return state2["style"]

    fake_user32_s3 = SimpleNamespace(
        GetWindowLongPtrW=_get_long_s3,
        SetWindowLongPtrW=lambda _h, _i, v: (state2["style"], state2.__setitem__("style", int(v)))[0],
        GetWindowLongW=_get_long_s3,
        SetWindowLongW=lambda _h, _i, v: (state2["style"], state2.__setitem__("style", int(v)))[0],
        SetWindowPos=lambda *_a: (state2.__setitem__("swp", state2["swp"] + 1), 0 if state2["swp"] == 1 else 1)[1],
    )
    with patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}), patch.object(
        ctypes, "WinDLL", return_value=fake_user32_s3
    ):
        assert overlay_mod._apply_win32_click_through(12345, False) is False
        assert state2["style"] == 0x80028
        assert overlay_mod._LAST_WIN32_CLICK_THROUGH_ACTUAL is None, "must report UNKNOWN (None), not stale pre-rollback flag"

    print("PASS [R3-4+S3] Win32 rollback restores native style; final readback failure reports UNKNOWN (None)")


def test_overlay_and_s4_sync_timeout() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtGui import QIcon, QImage
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon
    import main as main_mod
    import ui.overlay as overlay_mod

    app = QApplication.instance() or QApplication(sys.argv[:1])
    with patch.object(overlay_mod.SubtitleOverlay, "_poll_status_loop", lambda self: None), patch.object(
        overlay_mod.SubtitleOverlay, "_ws_loop", lambda self: None
    ):
        ov = overlay_mod.SubtitleOverlay(host="127.0.0.1", port=1)
    ov._save_geometry_and_prefs = lambda: None  # type: ignore[method-assign]

    # S1+P3-2: requires both endpoint sig and stop_generation before start
    errs = []
    ov.action_error.connect(errs.append)
    ov._live_endpoint_sig = ""
    ov._stop_gen = None
    ov._on_toggle_clicked()
    assert errs and "同步模型端點" in errs[-1]
    ov._on_health(
        {
            "instance_id": "inst-1",
            "live": {"stop_generation": 3},
            "translator": {"live_endpoint_sig": "openai_compat:abc", "live_provider_kind": "openai_compat", "live_provider_name": "Sakura-14B"},
        }
    )
    assert ov._stop_gen == 3 and ov._server_instance_id == "inst-1"
    assert not ov._cloud_lbl.isHidden()

    # Overlay sends expected_endpoint_sig, expected_stop_gen, expected_instance_id on start and keeps cancel enabled
    posted = []
    gate_start = threading.Event()

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, timeout=10.0):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            posted.append((url, json))
            if url.endswith("/start"):
                gate_start.wait(timeout=2.0)
                return _FakeResp(200, {"running": True, "starting": False, "stop_generation": 3})
            gate_start.set()
            return _FakeResp(200, {"running": False, "starting": False, "stop_generation": 4})

    with patch.object(overlay_mod.httpx, "Client", _FakeClient):
        ov._on_toggle_clicked()
        assert ov._pending_action == "start" and ov._toggle_btn.isEnabled() is True and ov._toggle_btn.text() == "■ 取消"
        ov._on_toggle_clicked()
        time.sleep(0.15)
        app.processEvents()
        start_posts = [p for u, p in posted if u.endswith("/v1/live/start")]
        assert start_posts and start_posts[0] == {
            "expected_endpoint_sig": "openai_compat:abc",
            "expected_stop_gen": 3,
            "expected_instance_id": "inst-1",
        }, start_posts
        assert any(u.endswith("/v1/live/stop") for u, _ in posted)
        assert ov._running is False and ov._pending_action is None

    # S3+S4+P3-6+P3-8 controller integration
    fake_api_app = SimpleNamespace(state=SimpleNamespace())
    with patch.object(main_mod, "get_autostart_enabled", return_value=False):
        ctrl = main_mod.ApplicationController(app, ov, "http://127.0.0.1:1", QIcon())
        ctrl._tray.isVisible = lambda: True
        messages = []
        ctrl._tray.showMessage = lambda t, m, icon, ms: messages.append((m, icon))

        # S4: queued sync request timing out from worker thread is CANCELLED before delayed GUI delivery
        err_holder = []

        def _worker_call():
            try:
                main_mod.fastapi_app.state.overlay_callbacks["apply_prefs"]({"click_through": True}, timeout_sec=0.05)
            except TimeoutError as exc:
                err_holder.append(str(exc))

        wt = threading.Thread(target=_worker_call)
        wt.start()
        wt.join(timeout=2.0)
        assert err_holder and "已取消操作" in err_holder[0], err_holder
        app.processEvents()  # Deliver the queued Qt signal AFTER timeout
        assert ov._click_through is False, "timed-out queued click_through request must NOT apply later!"

        # S3: unknown Win32 readback keeps locked state & emits uncertain warning
        ov._click_through = True
        with patch.object(overlay_mod, "_apply_win32_click_through", return_value=False):
            overlay_mod._LAST_WIN32_CLICK_THROUGH_ACTUAL = None
            assert ov.set_click_through(False) is True
            assert any("無法確認" in m and icon == QSystemTrayIcon.MessageIcon.Warning for m, icon in messages), messages
        ov._click_through = False
        ov._sync_click_through_ui()

        # P3-6
        ov._toggle_style()
        assert ctrl._prefs_snapshot["style"] == ov._style
        ctrl._tray.hide()
    _ = fake_api_app

    # P3-7: 460px compact toolbar & cinema transparent canvas
    ov.show()
    ov.resize(460, 180)
    app.processEvents()
    ov._show_toolbar()
    app.processEvents()
    assert ov._theme_btn.isHidden() and ov._style_btn.isHidden() and ov._level_bar.isHidden()
    assert ov._console_btn.width() >= 48 and ov._close_btn.width() >= 28
    assert ov._lock_btn.width() >= 30 and ov._pin_btn.width() >= 30

    ov.resize(800, 200)
    ov._pinned_toolbar = True
    ov._show_toolbar()
    ov.apply_prefs({"style": "cinema", "opacity": 0.35}, persist=False)
    app.processEvents()
    img = QImage(ov.size(), QImage.Format.Format_ARGB32)
    img.fill(0)
    ov.render(img)
    canvas_y = min(ov.height() - 20, ov._canvas.geometry().center().y())
    assert img.pixelColor(ov.width() // 2, canvas_y).alpha() == 0

    ov.prepare_quit()
    app.processEvents()
    print("PASS [OVERLAY+S4] isolated overlay, S1 payload, warmup cancel, S3 unknown state, S4 timeout cancel, P3-6/7")


def test_minor_fixes() -> None:
    tr = Translator.__new__(Translator)
    tr._session_mode = "live"
    tr._vram_status = []
    tr._last_speed = {"chars_per_sec": 42.5, "ttft_ms": 120, "elapsed_ms": 300, "provider_name": "Sakura-1.5B", "updated_at": time.monotonic() - 12.0}
    tel = tr.get_speed_telemetry()
    assert tel["chars_per_sec"] == 0.0 and tel["last_chars_per_sec"] == 42.5

    calls = 0
    lock = threading.Lock()

    def _fake_probe():
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.12)
        return {"available": True, "name": "TestGPU", "gpu_util_pct": 10, "vram_used_mb": 100, "vram_total_mb": 1000, "vram_pct": 10.0, "temp_c": 50}

    with gpu_mod._CACHE_LOCK:
        gpu_mod._CACHE_AT = 0.0
    with patch.object(gpu_mod, "_probe_nvidia_smi", side_effect=_fake_probe):
        threads = [threading.Thread(target=gpu_mod.get_gpu_telemetry) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert calls == 1

    if sys.platform == "win32":
        import winreg
        exe_str = str(desktop_app.get_launcher_exe_path())
        main_str = str(desktop_app.PROJECT_ROOT / "main.py")

        def _check_val(val: str) -> bool:
            class _FakeKey:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            with patch.object(winreg, "OpenKey", return_value=_FakeKey()), patch.object(
                winreg, "QueryValueEx", return_value=(val, 1)
            ):
                return desktop_app.get_autostart_enabled()

        assert _check_val(f'"{exe_str}" --no-overlay') is True
        assert _check_val(f'"{sys.executable}" "{main_str}" --no-overlay') is True
        assert _check_val(f'"C:\\evil\\helper.exe" --ref="{exe_str}"') is False
        assert _check_val(f'"{sys.executable}" "C:\\evil\\other.py" "{main_str}"') is False
    print("PASS [MINOR] HUD idle zeroing, GPU probe dedup, autostart exact cmdline check")


def main() -> int:
    asyncio.run(test_s1_and_p3_2_live_start_guards())
    asyncio.run(test_nemotron_chinese_streamrevise_start())
    asyncio.run(test_p3_4_capacity_reservation_and_flush_cancel())
    test_r3_4_and_s3_win32_rollback_cases()
    test_overlay_and_s4_sync_timeout()
    test_minor_fixes()
    print("ALL PHASE 3 REGRESSION TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
